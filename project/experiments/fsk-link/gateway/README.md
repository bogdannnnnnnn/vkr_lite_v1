# Pi E106 / SX1302 FSK receive-only check

This is a third topology, `pi-sx1302-sx1250-fsk-rx-only`: the Pi only listens, never sends or ACKs. It does not use the installed LoRa bridge, change unit files, or read or write production archives, analytics or site data. A CRC-good matching packet is evidence that the sender framing is compatible with this HAL/receiver. Zero matches is inconclusive; this is not a two-way link, delivery-rate, or range test.

## HAL profile

Use the Pi's existing, already-built E106 no-I²C-patched Semtech HAL **2.1.0**, with its working board-specific `libloragw/reset_lgw.sh`. Do not rebuild or install the HAL for this diagnostic. The build hashes the local source and libraries, checks the patch marker and linked version, and writes a separate binary to the ignored `gateway/.runtime/`.

- [Semtech V2.1.0 HAL API](https://github.com/Lora-net/sx1302_hal/blob/V2.1.0/libloragw/inc/loragw_hal.h) and [IF configuration/startup](https://github.com/Lora-net/sx1302_hal/blob/V2.1.0/libloragw/src/loragw_hal.c#L540-L705): IF9 is native FSK; the API accepts 500–250,000 bit/s and a right-aligned sync word. Configure IF9 on RF0 SX1250, IF offset 0 at 868.900 MHz, the selected RX bitrate, BW125, 3-byte `C1 94 C1`. Disable RF1, all other IF channels and TX.
- [V2.1.0 `sx1302_fsk_configure`](https://github.com/Lora-net/sx1302_hal/blob/V2.1.0/libloragw/src/loragw_sx1302.c#L715-L758): the receiver hardcodes 125 kHz, variable-length framing, CRC on (`CRC_IBM=0`), whitening (`DCFREE_ENC=2`), and a 255-byte maximum. These are not receive options of `lgw_rxif_setconf`; its implicit CRC fields apply to LoRa. The transmitting test peer must use compatible framing and CRC/whitening variants; the Pi does not configure TX deviation or preamble. The HAL initializes common modem hardware internally, but no LoRa receive channel is configured or logged here.
- The [FSK decode path](https://github.com/Lora-net/sx1302_hal/blob/V2.1.0/libloragw/src/loragw_sx1302.c#L2102-L2134) reports channel RSSI; signal RSSI and SNR are undefined for FSK. `rssic_uncalibrated` is not calibrated dBm. `count_us` is the HAL's wrapping concentrator counter, not Unix time. Host Unix/monotonic ns are batch observation times, not precise packet airtime.

The gateway accepts the ten points `25000`, `50000`, …, `250000` bit/s on the 25 kbit/s experiment grid. Each capture listens at one rate: omitting `--rate` keeps the 50000 bit/s default; for any other point, pass `--rate BPS` once and start a separate capture. The 275000 and 300000 bit/s points exceed the HAL's 250000 bit/s RX limit and are not available on this gateway.

The IF bandwidth stays fixed at 125 kHz. `R + 2 × deviation` is only a bandwidth estimate for the sender profile (for example, 100 kbit/s with 25 kHz deviation gives 150 kHz). Points whose estimate exceeds 125 kHz are experimental: the estimate neither rules out reception nor guarantees it. Accepting a bitrate for gateway RX does not authorize or change any transmission; verify sender settings and applicable RF permissions separately before transmitting.

## Operator-controlled maintenance on the Pi

Use the same account as the LoRa receiver (`pi4` on the existing installation). From `project/experiments/fsk-link/gateway`, build first, without a radio outage:

```bash
hal="$HOME/lora-diagnostics/vkr-sx1302-hal"
python3 -B capture.py --hal-root "$hal" build
```

Before the maintenance window, wait for the idle ESP sender's `INFO` to show `t_us >= next_tx_us` and preserve this boot through `RUN`. Start the sender only after the gateway writes a `ready` record with the agreed `bitrate_bps` to `rx.jsonl`, so the listening window is not spent on the ESP's cold-start hold.

`--seconds` is an integer from 1 to 900 and defaults to 30. The worker measures listening time with a monotonic clock after HAL startup; the launcher's watchdog allows the requested time plus 15 s for worker startup/shutdown. For a full 9,600-byte real XYZ window, use the same run ID and bitrate on both ends; on the ESP sender use `--rate "$rate" --mode xyz --window-9600 --ack 0 --factor 110`. Allow for acquisition, all inter-packet pacing, and operator coordination (for example, `--seconds 600` on the gateway). Do not reduce the sender's pacing to fit the capture. Agree on a maintenance window covering the entire check and service restoration.

Coordinate the matching run ID and source with the experiment operator. Do not start another concentrator tool or let any other operator restart the LoRa service during the check. The existing `/tmp/vkr-e106-diagnostic.lock` must be a regular file created by the maintainer; the diagnostic never creates, modifies, or removes it. If missing, stop and consult the maintainer. Run this in a local or persistent Pi console, after confirming the old unit points at this same concentrator. Only the operator's shell changes the active state of the existing LoRa unit and only when needed:

```bash
(
  set -e
  unit=vibration-lora.service
  run_id=0x1234abcd  # replace with the sender's run ID
  rate=50000       # select one gateway RX point, matching the sender
  seconds=30       # choose a longer window for paced XYZ
  test "$(systemctl show "$unit" -p LoadState --value)" = loaded
  original="$(systemctl show "$unit" -p ActiveState --value)"
  case "$original" in active|inactive) ;; *) echo "Unexpected state: $original" >&2; exit 1 ;; esac
  echo "Original $unit state: $original"
  sudo -v
  restore() {
    rc=$?
    trap - EXIT
    trap '' HUP INT TERM
    if [ "$original" = active ]; then
      if ! sudo -n systemctl start "$unit" || ! systemctl is-active --quiet "$unit"; then
        echo "RESTORE FAILED: verify the diagnostic has ended, then run: sudo systemctl start $unit" >&2
        exit 1
      fi
    fi
    exit "$rc"
  }
  trap restore EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
  if [ "$original" = active ]; then sudo -n systemctl stop "$unit"; fi
  test "$(systemctl show "$unit" -p ActiveState --value)" = inactive
  # Privileged check also sees users that pi4's fuser might not.
  fuser_status=0
  owners="$(sudo -n fuser -v /dev/spidev0.0 2>&1)" || fuser_status=$?
  if [ "$fuser_status" -ne 1 ] || [ -n "$owners" ]; then
    echo "SPI busy or check failed: $owners" >&2; exit 1
  fi
  python3 -B capture.py --hal-root "$hal" run --run-id "$run_id" --seconds "$seconds" --rate "$rate"
)
```

If `fuser` reports an error (rather than no owner), abort. The launcher independently requires the LoRa unit to be inactive and no visible SPI owner while holding the same nonblocking flock as the LoRa receiver. It always attempts the board-specific reset-stop after attempting reset-start, including on startup/capture failure, Ctrl-C and termination. Do not use `kill -9` for normal cancellation. If a hard kill, power loss or a failed restoration prevents cleanup, verify that no diagnostic/other SPI owner remains, check `run.json` (or its absence), and have the maintainer recover the concentrator before restoring LoRa **only if** its recorded original state was active. Do not restart or reconfigure analytics or site services.

## Results

Each invocation that gets exclusive access prints and creates a fresh `gateway/.runtime/pi-sx1302-sx1250-fsk-rx-only-*` dataset, even for a repeated run ID. `rx.jsonl` starts with `ready` after HAL startup and ends with a `summary`. Both `ready` and `run.json` record `bitrate_bps`; older datasets have a bare `ready` and record their 50,000 bit/s profile in `run.json`. `rx` records retain CRC-good packets only if the RF/IF, HAL-reported bitrate, and parent header (`F5 01`, data/ack, matching little-endian run ID, length agreement, reserved byte zero) match. They include raw parent frame hex, CRC status/value, sequence/attempt and observation timestamps. Other packets are counted by rejection reason, not saved. `run.json` records topology, profile, timestamps, termination state and reset results; `hal.log` is the separate vendor/worker output. Use `run.json` with the RX summary; an incomplete run or cleanup error is not a successful diagnostic.

Local offline tests: `python3 -B -m unittest -v test_capture` from this directory. The C worker tests compile against a stub HAL if `cc` is available; they do not use radio hardware.
