# LAN NOT RADIO — TCP/UDP application benchmark

Python 3.9+, standard library only. Run the server in the foreground on the Pi
(e.g. in an SSH session) and the client on the Mac. Use the actual IPv4 addresses of
the intended LAN interfaces. No root, service installation, or firewall changes.

Generate one fresh secret on the Mac, in a private location where `PRIVATEFILE`
does not already exist. Transfer the resulting binary file to the Pi over SSH,
ensuring the file on **each** host is owned by the user running the benchmark and
has mode `0600` (or `0400`). Do not print or put the token contents on a command line.

```sh
(umask 077; set -C; python3 -B -c 'import secrets,sys; sys.stdout.buffer.write(secrets.token_bytes(32))' > PRIVATEFILE)
```

```sh
# Raspberry Pi (first; wait for "Serving")
python3 -B lan.py serve --bind IPV4_PI --peer IPV4_MAC --port PORT --token-file PRIVATEFILE --seconds 240

# Mac
python3 -B lan.py run --host IPV4_PI --bind IPV4_MAC --port PORT --token-file PRIVATEFILE --output NEW_DIR
```

Use the same nonprivileged port (TCP and UDP); the client output directory must
not exist, and its parent must exist. The server has an overall time limit
including waiting for the client and exits after one authenticated completion.
The client also has a wall-clock duration limit based on its monotonic clock.
HMAC authenticates commands, frames, and Pi evidence; it does not encrypt data.

## What is measured

- 20 cases: TCP, then UDP, each from 25,000 to 250,000 application bits/s in
  25,000-bit/s increments. Each case offers 24 numbered 192-byte application
  frames on a monotonic schedule. TCP uses length-prefixed data records on the
  control stream; UDP uses actual datagrams, each sent once and never retried.
  UDP reports use TCP. The Pi allows 200 ms after the authenticated UDP end
  command for in-flight datagrams, then closes that receive window.
- For each attributable frame, the Pi independently generates the expected
  payload, compares all 192 bytes (including duplicate arrivals), and records
  both SHA-256 values. A frame with a bad HMAC is counted as rejected, not
  attributed to its unauthenticated sequence number. A sequence is missing
  unless at least one authenticated byte-correct payload for it was received.
- TX time is immediately before the Mac socket send; its completion time
  indicates when the call returned, not delivery. RX time is when Pi userspace
  has read a complete TCP record or UDP datagram; it is not a kernel or link
  timestamp. Rates use `(N-1) × 192 × 8 / (last_ns-first_ns in seconds)` within
  one host: successful sends for TX, first byte-correct arrivals per sequence
  for RX goodput. A shortfall in RX coverage is visible in the summary; a short
  observed span over surviving RX frames may still yield a high reported rate.
  No cross-clock latency or physical link rate is inferred.
- I/O bytes are data-record socket bytes (framing and HMAC included, control
  records and network headers excluded). A failed TCP `sendall` has unknown
  byte count; truncated UDP reads report copied bytes, not original length.
  TCP retransmissions, if any, are not measured.

## Mac archive

- `mac_tx.jsonl`: source TX events with sequence, intended and observed TX
  monotonic times, completion time, application hash, and requested/known I/O.
- `pi_verified.jsonl`: exact authenticated Pi bodies as JSON strings plus
  `hmac_sha256`, including individual raw RX events. Reverify a line using
  HMAC-SHA256 with the private token and input
  `b"fsk-link/lan/v1:P" + body.encode("ascii")`. Each trial report commits to its
  ordered RX records by hashing the concatenation of four-byte big-endian
  record length and `b"P" + body.encode("ascii") + bytes.fromhex(hmac_sha256)`
  for each RX event. Session, group and event index are checked by the client.
- `summary.csv`: all 20 cases, including partial/unattempted cases. For an
  unverified report, counts describe only evidence actually collected; missing
  evidence is not proof of network loss. Duplicates, corrupt/rejected frames,
  missing sequences, unavailable rate observations, cap overruns, or missing
  trial reports prevent a case from being marked `ok`.
- `run.json`: topology, endpoints, final completion verification, and overall
  status. The Mac returns `0` only for an authenticated complete grid, `1` for
  a partial run with an archive, or `2` for a CLI/setup error.

This is a LAN measurement, not a radio measurement.
