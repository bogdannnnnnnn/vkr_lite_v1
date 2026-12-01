import asyncio, json, hmac, time
from ..protocol import Packet, SERVICE_UUID, DATA_UUID, COMMAND_UUID, sign


async def receiver(store, submit, status):
    from bleak import BleakClient, BleakScanner

    slots = asyncio.Semaphore(3)

    async def receive(device):
        with store.lock:
            matching = [
                r for id, r in store.runtime.items() if device.name == "Vib-" + id[-4:]
            ]
            healthy = any(
                r.transport == "wifi" and time.monotonic() - r.seen < 5
                for r in matching
            )
        if healthy:
            return
        async with slots:
            phase = "connect"
            frame = bytearray()
            try:
                async with BleakClient(device, timeout=12) as client:
                    phase = "subscribe"
                    done = asyncio.Event()

                    def notification(_, data):
                        if len(frame) + len(data) > 16000:
                            frame.clear()
                            done.set()
                            return
                        frame.extend(data)
                        if frame.endswith(b"\n"):
                            done.set()

                    await client.start_notify(DATA_UUID, notification)
                    phase = "request"
                    await client.write_gatt_char(COMMAND_UUID, b"get", response=True)
                    phase = "frame"
                    await asyncio.wait_for(done.wait(), 8)
                    phase = "validate"
                    envelope = json.loads(frame)
                    payload = envelope["payload"].encode()
                    p = Packet.model_validate_json(payload)
                    with store.lock:
                        d = store.device(p.device_id)
                    if (
                        not d
                        or not d["enabled"]
                        or not hmac.compare_digest(
                            envelope["mac"], sign(d["token"], payload)
                        )
                    ):
                        raise ValueError("BLE signature rejected")
                    await submit(p, "ble")
                    await client.write_gatt_char(COMMAND_UUID, b"ack", response=True)
                    status["ble"] = "receiving"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                status["ble"] = (
                    f"retry: {phase} {type(exc).__name__} ({len(frame)} bytes)"
                )
                status["ble_last_error"] = status["ble"]

    while True:
        try:
            status["ble"] = "scanning"
            devices = await BleakScanner.discover(
                timeout=3, service_uuids=[SERVICE_UUID]
            )
            # At most 3 connections and 10 known candidates per scan round.
            await asyncio.gather(*(receive(device) for device in devices[:10]))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status["ble"] = "unavailable: " + str(exc)[:160]
        await asyncio.sleep(1)
