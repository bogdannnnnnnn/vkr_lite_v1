#!/usr/bin/env python3
"""Authenticated, durable LoRa summary/XYZ receiver for the E106 HAL bridge.

This is a private raw-LoRa link, not a LoRaWAN network server. An ACK is sent
only after the registered sensor's HMAC is checked and its data is committed.
"""
import argparse
import fcntl
import json
import math
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from vibration.transports.lora_link import LinkStore
except ImportError:
    from lora_link import LinkStore


def airtime_ms(size, sf, bandwidth=125000):
    symbol = (2 ** sf) / bandwidth
    payload_symbols = 8 + max(math.ceil((8 * size - 4 * sf + 28 + 16) / (4 * sf)) * 5, 0)
    return math.ceil(((12 if sf <= 6 else 8) + 4.25 + payload_symbols) * symbol * 1000)


def power_status():
    value = subprocess.check_output(['vcgencmd', 'get_throttled'], text=True).strip()
    return value, int(value.split('=')[1], 16)


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('w') as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hal-root', type=Path, required=True)
    parser.add_argument('--frequency', type=int, choices=(868900000, 869100000), required=True)
    parser.add_argument('--bandwidth', type=int, choices=(125000, 250000), default=125000,
                        help='250 kHz requires 868900000 Hz and the SX1302 service channel')
    parser.add_argument('--fleet-db', type=Path, default=Path.home()/'.local/share/vibration-lab/fleet.sqlite3')
    parser.add_argument('--archive', type=Path, default=Path.home()/'.local/share/vibration-lab/lora-link.sqlite3')
    parser.add_argument('--status-file', type=Path, default=Path.home()/'.local/share/vibration-lab/lora-link-status.json')
    parser.add_argument('--pa', type=int, choices=(0, 1), default=0,
                        help='External E106 PA enable; output power has not been calibrated')
    parser.add_argument('--duration', type=float, default=0, help='Bounded test seconds; zero runs as a service')
    parser.add_argument('--test-drop-first-ack-count', type=int, default=0,
                        help='Explicit fault injection: commit but skip this many first-time ACKs')
    args = parser.parse_args()
    if args.duration < 0 or not 0 <= args.test_drop_first_ack_count <= 10:
        parser.error('Invalid test limit')
    if args.bandwidth == 250000 and args.frequency != 868900000:
        parser.error('250 kHz is restricted to 868900000 Hz')
    directory = args.hal_root.resolve()/'libloragw'
    lock = open('/tmp/vkr-e106-diagnostic.lock', 'w')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    owner = subprocess.run(['fuser', '/dev/spidev0.0'], capture_output=True, text=True)
    if owner.returncode == 0:
        raise RuntimeError('Concentrator already owned by another process')
    store = LinkStore(args.archive, args.fleet_db)
    start = time.monotonic()
    running = True
    proc = None
    pending = None
    tx_active = None
    tx_id = 0
    next_ack = 0.0
    # Persist only a transmission cooldown across service restarts, not keys.
    duty_file = args.status_file.with_name('lora-link-duty.json')
    try:
        prior = json.loads(duty_file.read_text())
        # 60 s is a conservative maximum after a clock step or an unclean stop.
        next_ack = start + max(0.0, min(60.0, float(prior['next_tx_epoch'])-time.time()))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    counts = {k: 0 for k in ('crc_ok', 'crc_error', 'authenticated', 'duplicates',
                             'rejected', 'ack_sent', 'ack_failed', 'ack_duty_deferred',
                             'test_ack_dropped')}
    state = {'state': 'starting', 'frequency_hz': args.frequency,
              'bandwidth_hz': args.bandwidth, 'coding_rate': '4/5',
             'pa_enabled': bool(args.pa), 'pwr_idx': 0,
             'connector_power_calibrated': False,
             'rssi_calibrated': False, 'ack_after_durable_commit': True,
             'duty_cycle_upper_bound': 1/110,
             'started_at': time.time(), 'counters': counts}

    def emit(event):
        print(json.dumps(event, ensure_ascii=False, separators=(',', ':')), flush=True)

    def save():
        state['updated_at'] = time.time()
        state['uptime_s'] = round(time.monotonic()-start, 2)
        state['archive'] = store.status()
        atomic_json(args.status_file, state)

    def stop(signum, frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        value, bits = power_status()
        state['power_before'] = value
        if bits & 5:
            raise RuntimeError('Active Pi undervoltage/throttling: '+value)
        proc = subprocess.Popen([
            str(directory/'vkr_link'), '--frequency', str(args.frequency),
            '--bandwidth', str(args.bandwidth),
            '--pa', str(args.pa), '--pwr-idx', '0',
        ], cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=None, bufsize=0)
        select = selectors.DefaultSelector()
        select.register(proc.stdout, selectors.EVENT_READ)
        receive_buffer = b''
        last_save = last_power = 0.0
        while running and (not args.duration or time.monotonic()-start < args.duration):
            now = time.monotonic()
            if proc.poll() is not None:
                raise RuntimeError('Radio bridge exited: '+str(proc.returncode))
            for key, mask in select.select(.02):
                chunk = os.read(key.fileobj.fileno(), 65536)
                if not chunk:
                    raise RuntimeError('Radio bridge closed its output')
                receive_buffer += chunk
                if len(receive_buffer) > 131072:
                    raise RuntimeError('Radio bridge output exceeds buffer limit')
                while b'\n' in receive_buffer:
                    raw, receive_buffer = receive_buffer.split(b'\n', 1)
                    try:
                        event = json.loads(raw)
                    except (ValueError, UnicodeError):
                        raise RuntimeError('Non-JSON radio bridge output')
                    kind = event.get('type')
                    if kind == 'ready':
                        state['state'] = 'receiving'
                        emit(event)
                    elif kind == 'rx':
                        if not event.get('crc_ok'):
                            counts['crc_error'] += 1
                            continue
                        counts['crc_ok'] += 1
                        try:
                            frame = bytes.fromhex(event.get('payload_hex', ''))
                            accepted = store.accept(frame, event)
                        except (ValueError, PermissionError) as exc:
                            counts['rejected'] += 1
                            emit({'type':'rejected','reason':str(exc)})
                            continue
                        counts['authenticated'] += 1
                        counts['duplicates'] += int(accepted['duplicate'])
                        visible = {k:v for k,v in accepted.items() if k != 'ack_hex'}
                        visible['radio'] = {k:v for k,v in event.items() if k != 'payload_hex'}
                        state['last_received'] = visible
                        emit({'type':'delivered', **visible})
                        if args.test_drop_first_ack_count and not accepted['duplicate']:
                            args.test_drop_first_ack_count -= 1
                            counts['test_ack_dropped'] += 1
                            emit({'type':'test_ack_dropped','seq':accepted['seq']})
                            continue
                        # A reply too late for the sensor's RX window is useless;
                        # keep the committed frame and ACK its next retransmission.
                        now = time.monotonic()
                        if now < next_ack or tx_active or pending:
                            counts['ack_duty_deferred'] += 1
                            emit({'type':'ack_deferred','seq':accepted['seq'],
                                  'wait_ms':max(0,int((next_ack-now)*1000))})
                            continue
                        sf = int(event['sf'])
                        if not 5 <= sf <= 9 or event.get('bandwidth_hz') != args.bandwidth:
                            raise RuntimeError('Unexpected SF from authenticated sensor')
                        rx_at = event.get('received_monotonic_ms', now*1000)/1000
                        ack_airtime = airtime_ms(
                            len(bytes.fromhex(accepted['ack_hex'])), sf, args.bandwidth)/1000
                        latest_start = rx_at + 1.25 - ack_airtime
                        if now+.12 > latest_start:
                            counts['ack_duty_deferred'] += 1
                            emit({'type':'ack_deferred','reason':'receive_window_expired',
                                  'seq':accepted['seq']})
                            continue
                        pending = {'at':time.monotonic()+.12, 'sf':sf,
                                    'hex':accepted['ack_hex'],'seq':accepted['seq'],
                                    'latest_start':latest_start}
                    elif kind == 'tx_done':
                        if not tx_active or event.get('id') != tx_active['id']:
                            raise RuntimeError('Unexpected radio TX result')
                        if event.get('ok'):
                            counts['ack_sent'] += 1
                        else:
                            counts['ack_failed'] += 1
                        # Full off-time after observed completion also covers
                        # disk delays and latency before the bridge starts TX.
                        guard_s = airtime_ms(
                            len(bytes.fromhex(tx_active['hex'])), tx_active['sf'],
                            args.bandwidth)*110/1000
                        if not event.get('ok'):
                            guard_s = max(guard_s, 60)
                        next_ack = time.monotonic()+guard_s
                        atomic_json(duty_file, {'next_tx_epoch':time.time()+guard_s})
                        emit(event)
                        tx_active = None
                    elif kind == 'tx_started':
                        emit(event)
                    elif kind == 'error':
                        raise RuntimeError('Radio bridge error: '+str(event.get('error')))
            now = time.monotonic()
            if pending and now >= pending['at']:
                if now > pending['latest_start']:
                    counts['ack_duty_deferred'] += 1
                    emit({'type':'ack_deferred','reason':'receive_window_expired',
                          'seq':pending['seq']})
                    pending = None
                    continue
                tx_id += 1
                tx_active = {**pending,'id':tx_id,'deadline':now+5}
                # Reserve airtime before asking the bridge: crashes cannot allow
                # immediate repeated transmissions after service restart.
                guard_s = airtime_ms(
                    len(bytes.fromhex(pending['hex'])), pending['sf'], args.bandwidth)*110/1000
                next_ack = now+guard_s
                atomic_json(duty_file, {'next_tx_epoch':time.time()+guard_s})
                if time.monotonic() > pending['latest_start']:
                    counts['ack_duty_deferred'] += 1
                    emit({'type':'ack_deferred','reason':'duty_record_write_too_slow',
                          'seq':pending['seq']})
                    pending = None
                    tx_active = None
                    continue
                command = f"TX {tx_id} {pending['sf']} {pending['hex']}\n"
                proc.stdin.write(command.encode('ascii'))
                proc.stdin.flush()
                pending = None
            if tx_active and now > tx_active['deadline']:
                raise RuntimeError('ACK transmission completion deadline exceeded')
            if now-last_power >= 10:
                value,bits = power_status()
                state['power_current'] = value
                if bits & 5:
                    raise RuntimeError('Active Pi undervoltage/throttling: '+value)
                last_power=now
            if now-last_save >= 5:
                save()
                last_save=now
        state['state'] = 'stopped'
    except Exception as exc:
        state['state'] = 'error'
        state['error'] = str(exc)
        emit({'type':'receiver_error','error':str(exc)})
    finally:
        if proc is not None and proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill(); proc.wait()
        state['bridge_exit_code'] = proc.returncode if proc else None
        try:
            reset = subprocess.run(['./reset_lgw.sh','stop'],cwd=directory,
                                   capture_output=True,text=True,timeout=5)
            state['reset_exit_code']=reset.returncode
        except Exception as exc:
            state['reset_error']=type(exc).__name__
        if state['bridge_exit_code'] not in (None, 0) and not state.get('error'):
            state['error'] = 'Radio bridge did not stop cleanly'
        if state.get('reset_exit_code', 1) != 0 and not state.get('error'):
            state['error'] = 'Concentrator reset failed'
        try:
            state['power_after'] = power_status()[0]
        except Exception as exc:
            state['power_after_error'] = type(exc).__name__
            state.setdefault('error','Could not read final Pi power status')
        if state.get('error'):
            state['state'] = 'error'
        save()
        if hasattr(store,'close'):
            store.close()
        lock.close()
    return 1 if state.get('error') else 0


if __name__ == '__main__':
    raise SystemExit(main())
