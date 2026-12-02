#!/usr/bin/env python3
"""Authenticated, bounded IPv4 LAN application-rate benchmark (not radio)."""

import argparse
import csv
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import select
import socket
import stat
import struct
import sys
import time


TOPOLOGY = "LAN NOT RADIO"
FRAMES = 24
SIZE = 192
GRID = tuple((transport, rate) for transport in ("tcp", "udp")
             for rate in range(25000, 250001, 25000))
WINDOW = 240
IO_TIMEOUT = 5
TRIAL_TIMEOUT = 8
UDP_GRACE = 0.2
RX_CAP = 4 * FRAMES
MAX_RECORD = 2048
PREFIX = struct.Struct("!I")
DATA_HEADER = struct.Struct("!16sBH")
TAG_SIZE = 32
DATA_SIZE = DATA_HEADER.size + SIZE + TAG_SIZE
CLIENT, PI, DATA = b"M", b"P", b"D"


class BenchmarkError(Exception):
    pass


def ipv4(text):
    try:
        address = ipaddress.IPv4Address(text)
        if address.is_unspecified or address.is_multicast or int(address) == 0xffffffff:
            raise ValueError
        return str(address)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a specific unicast IPv4 address")


def token(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        meta = os.fstat(f.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            raise BenchmarkError("token file must be a private regular file owned by the current user")
        key = f.read(33)
    if len(key) != 32:
        raise BenchmarkError("token file must contain exactly 32 raw bytes")
    return key


def remaining(deadline):
    delay = deadline - time.monotonic()
    if delay <= 0:
        raise TimeoutError("benchmark deadline reached")
    return delay


def fields(kind, **values):
    return dict(kind=kind, **values)


def require(condition, message):
    if not condition:
        raise BenchmarkError(message)


def encoded(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("ascii")


def signed(key, domain, body):
    return body + hmac.digest(key, b"fsk-link/lan/v1:" + domain + body, "sha256")


def authenticate(key, domain, packet):
    body = packet[:-TAG_SIZE]
    return hmac.compare_digest(signed(key, domain, body)[-TAG_SIZE:], packet[-TAG_SIZE:])


def read_exact(sock, count, deadline):
    data = bytearray()
    while len(data) < count:
        sock.settimeout(remaining(deadline))
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise BenchmarkError("TCP connection closed before expected evidence")
        data.extend(chunk)
    return bytes(data)


def recv_record(sock, deadline):
    deadline = min(deadline, time.monotonic() + IO_TIMEOUT)
    length, = PREFIX.unpack(read_exact(sock, PREFIX.size, deadline))
    require(1 + TAG_SIZE <= length <= MAX_RECORD, "invalid TCP record length")
    return read_exact(sock, length, deadline), time.monotonic_ns()


def send_record(sock, packet, deadline):
    sock.settimeout(min(IO_TIMEOUT, remaining(deadline)))
    sock.sendall(PREFIX.pack(len(packet)) + packet)


def send_control(sock, key, direction, value, deadline):
    record = direction + signed(key, direction, encoded(value))
    send_record(sock, record, deadline)
    return record


def parse_control(key, direction, record):
    require(record[:1] == direction and authenticate(key, direction, record[1:]),
            "unauthenticated control record")
    try:
        body = record[1:-TAG_SIZE]
        value = json.loads(body.decode("ascii"))
    except (ValueError, RecursionError):
        raise BenchmarkError("malformed control JSON")
    require(isinstance(value, dict), "malformed control object")
    try:
        canonical = encoded(value)
    except (ValueError, RecursionError):
        raise BenchmarkError("malformed control values")
    require(canonical == body, "noncanonical control object")
    return value


def expect(sock, key, direction, expected, deadline):
    packet, _ = recv_record(sock, deadline)
    require(parse_control(key, direction, packet) == expected, "unexpected control message")


def nonce(value):
    require(isinstance(value, str) and len(value) == 32, "invalid session nonce")
    try:
        decoded = bytes.fromhex(value)
    except ValueError:
        raise BenchmarkError("invalid session nonce")
    require(len(decoded) == 16 and decoded.hex() == value, "invalid session nonce")
    return decoded


def pattern(group, seq):
    return hashlib.shake_256(b"fsk-link/lan/payload/v1:" + struct.pack("!BH", group, seq)).digest(SIZE)


def sha(payload):
    return hashlib.sha256(payload).hexdigest()


def commit_event(digest, record):
    digest.update(PREFIX.pack(len(record)))
    digest.update(record)


def inspect_packet(key, sid, group, packet, at_ns, io_bytes, truncated, seen):
    event = dict(rx_ns=at_ns, io_bytes=io_bytes, truncated=truncated, seq=None,
                 payload_bytes=None, sha256=None, expected_sha256=None, duplicate=False)
    if truncated or len(packet) != DATA_SIZE:
        return dict(event, result="length")
    if not authenticate(key, DATA, packet):
        return dict(event, result="bad_hmac")
    packet_sid, packet_group, seq = DATA_HEADER.unpack_from(packet)
    if packet_sid != sid or packet_group != group:
        return dict(event, result="wrong_session_or_group")
    if seq >= FRAMES:
        return dict(event, result="seq_out_of_range", seq=seq)
    payload = packet[DATA_HEADER.size:-TAG_SIZE]
    expected = pattern(group, seq)
    duplicate = seq in seen
    seen.add(seq)
    return dict(event, result="ok" if payload == expected else "corrupt", seq=seq,
                payload_bytes=len(payload), sha256=sha(payload), expected_sha256=sha(expected),
                duplicate=duplicate)


def receive_trial(tcp, udp, source, key, sid, group, transport, deadline):
    events, seen = [], set()
    cap_hit = False
    end = fields("end", session=sid.hex(), group=group)
    if transport == "tcp":
        while True:
            record, at_ns = recv_record(tcp, deadline)
            if record[:1] != DATA:
                require(parse_control(key, CLIENT, record) == end, "unexpected TCP trial end")
                return events, cap_hit
            require(len(events) < RX_CAP, "TCP trial exceeded receive cap")
            events.append(inspect_packet(key, sid, group, record[1:], at_ns,
                                         len(record) + PREFIX.size, False, seen))

    drain_until = None
    while True:
        now = time.monotonic()
        if drain_until is not None and drain_until <= deadline and now >= drain_until:
            return events, cap_hit
        stop = deadline if drain_until is None else min(deadline, drain_until)
        if now >= stop:
            raise TimeoutError("UDP trial receive deadline reached")
        ready, _, _ = select.select([tcp, udp] if drain_until is None else [udp],
                                    [], [], stop - now)
        if not ready:
            if drain_until is not None and drain_until <= deadline:
                return events, cap_hit
            raise TimeoutError("UDP trial timed out waiting for end")
        if tcp in ready:
            expect(tcp, key, CLIENT, end, deadline)
            drain_until = time.monotonic() + UDP_GRACE
        if udp in ready:
            try:
                packet, _, flags, address = udp.recvmsg(DATA_SIZE)
            except BlockingIOError:
                continue
            at_ns = time.monotonic_ns()
            if address == source:
                if len(events) >= RX_CAP:
                    cap_hit = True
                else:
                    events.append(inspect_packet(key, sid, group, packet, at_ns, len(packet),
                                                 bool(flags & socket.MSG_TRUNC), seen))


def handshake(tcp, key, deadline):
    deadline = min(deadline, time.monotonic() + IO_TIMEOUT)
    record, _ = recv_record(tcp, deadline)
    opening = parse_control(key, CLIENT, record)
    nonce(opening.get("client_nonce"))
    require(opening == fields("open", client_nonce=opening["client_nonce"]),
            "unexpected opening message")
    sid = os.urandom(16)
    send_control(tcp, key, PI, fields("challenge", client_nonce=opening["client_nonce"],
                                     session=sid.hex()), deadline)
    record, _ = recv_record(tcp, deadline)
    hello = parse_control(key, CLIENT, record)
    udp_port = hello.get("udp_port")
    require(type(udp_port) is int and 1024 <= udp_port <= 65535
            and hello == fields("hello", session=sid.hex(), udp_port=udp_port),
            "invalid handshake response")
    return sid, udp_port


def serve(args, key):
    deadline = time.monotonic() + args.seconds
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((args.bind, args.port))
        udp.bind((args.bind, args.port))
        udp.setblocking(False)
        listener.listen(4)
        print(f"Serving {TOPOLOGY} on {args.bind}:{args.port} for peer {args.peer}", flush=True)
        for _ in range(16):
            listener.settimeout(remaining(deadline))
            tcp, address = listener.accept()
            with tcp:
                if address[0] != args.peer:
                    continue
                tcp.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                try:
                    sid, udp_port = handshake(tcp, key, deadline)
                except (BenchmarkError, OSError):
                    continue
                for group, (transport, rate) in enumerate(GRID):
                    trial_deadline = min(deadline, time.monotonic() + TRIAL_TIMEOUT)
                    expect(tcp, key, CLIENT, fields("begin", session=sid.hex(), group=group,
                                                   transport=transport, target_bps=rate), trial_deadline)
                    send_control(tcp, key, PI, fields("ready", session=sid.hex(), group=group),
                                 trial_deadline)
                    events, cap_hit = receive_trial(tcp, udp, (args.peer, udp_port), key, sid,
                                                    group, transport, trial_deadline)
                    digest = hashlib.sha256()
                    for index, event in enumerate(events):
                        record = send_control(tcp, key, PI,
                                              fields("rx", session=sid.hex(), group=group,
                                                     index=index, **event), trial_deadline)
                        commit_event(digest, record)
                    send_control(tcp, key, PI,
                                 fields("report", session=sid.hex(), group=group, count=len(events),
                                        events_sha256=digest.hexdigest(), rx_cap_hit=cap_hit),
                                 trial_deadline)
                expect(tcp, key, CLIENT, fields("finish", session=sid.hex(), groups=len(GRID)), deadline)
                send_control(tcp, key, PI, fields("finished", session=sid.hex(), groups=len(GRID)),
                             deadline)
                print("Authenticated grid completion", flush=True)
                return 0
        raise BenchmarkError("connection attempt cap reached without an authenticated session")


def line(f, value):
    print(encoded(value).decode("ascii"), file=f)


def pi_record(tcp, key, evidence, deadline):
    record, _ = recv_record(tcp, deadline)
    value = parse_control(key, PI, record)
    line(evidence, dict(body=record[1:-TAG_SIZE].decode("ascii"),
                        hmac_sha256=record[-TAG_SIZE:].hex()))
    return value, record


def transmit(tcp, udp, key, sid, group, transport, rate, deadline, events):
    start = time.monotonic_ns()
    for seq in range(FRAMES):
        payload = pattern(group, seq)
        packet = signed(key, DATA, DATA_HEADER.pack(sid, group, seq) + payload)
        due_ns = start + seq * SIZE * 8 * 1_000_000_000 // rate
        delay = (due_ns - time.monotonic_ns()) / 1e9
        if delay > 0:
            time.sleep(min(delay, remaining(deadline)))
        sock = tcp if transport == "tcp" else udp
        wire = PREFIX.pack(1 + len(packet)) + DATA + packet if transport == "tcp" else packet
        sock.settimeout(min(IO_TIMEOUT, remaining(deadline)))
        tx_ns = time.monotonic_ns()
        io_bytes = None
        try:
            if transport == "tcp":
                tcp.sendall(wire)
                io_bytes = len(wire)
            else:
                io_bytes = udp.send(packet)
            require(io_bytes == len(wire), "short UDP send")
        finally:
            done_ns = time.monotonic_ns()
            events.append(fields("tx", session=sid.hex(), group=group, transport=transport,
                                 target_bps=rate, seq=seq, payload_bytes=SIZE, sha256=sha(payload),
                                 due_ns=due_ns, tx_ns=tx_ns, done_ns=done_ns, io_bytes=io_bytes,
                                 io_requested_bytes=len(wire), sent=io_bytes == len(wire)))


def check_rx(value, group, seen):
    keys = {"kind", "session", "group", "index", "rx_ns", "io_bytes", "truncated", "seq",
            "payload_bytes", "sha256", "expected_sha256", "duplicate", "result"}
    require(value.keys() == keys and type(value["rx_ns"]) is int and value["rx_ns"] >= 0
            and type(value["io_bytes"]) is int and 0 <= value["io_bytes"] <= MAX_RECORD + PREFIX.size
            and type(value["truncated"]) is bool and type(value["duplicate"]) is bool,
            "invalid RX event")
    result, seq = value["result"], value["seq"]
    if result in ("ok", "corrupt"):
        size = DATA_SIZE + (1 + PREFIX.size if GRID[group][0] == "tcp" else 0)
        require(type(seq) is int and 0 <= seq < FRAMES and value["payload_bytes"] == SIZE
                and value["io_bytes"] == size and not value["truncated"],
                "invalid RX sequence or payload size")
        expected = sha(pattern(group, seq))
        digest = value["sha256"]
        require(isinstance(digest, str) and len(digest) == 64
                and all(c in "0123456789abcdef" for c in digest)
                and value["expected_sha256"] == expected
                and (digest == expected) == (result == "ok")
                and value["duplicate"] == (seq in seen), "inconsistent RX integrity evidence")
        seen.add(seq)
    else:
        require(result in ("length", "bad_hmac", "wrong_session_or_group", "seq_out_of_range")
                and (type(seq) is int and FRAMES <= seq <= 65535 if result == "seq_out_of_range"
                     else seq is None)
                and all(value[k] is None for k in ("payload_bytes", "sha256", "expected_sha256"))
                and not value["duplicate"], "invalid rejected RX event")


def collect(tcp, key, sid, group, evidence, deadline, events):
    digest, seen = hashlib.sha256(), set()
    for index in range(RX_CAP + 1):
        value, record = pi_record(tcp, key, evidence, deadline)
        if value.get("kind") == "rx":
            require(index < RX_CAP and value.get("session") == sid and value.get("group") == group
                    and value.get("index") == index, "RX event missing, repeated, or out of order")
            check_rx(value, group, seen)
            require(not events or value["rx_ns"] >= events[-1]["rx_ns"], "RX time went backwards")
            events.append(value)
            commit_event(digest, record)
            continue
        cap = value.get("rx_cap_hit")
        require(type(cap) is bool and (not cap or index == RX_CAP)
                and value == fields("report", session=sid, group=group, count=index,
                                    events_sha256=digest.hexdigest(), rx_cap_hit=cap),
                "missing or inconsistent authenticated report")
        return cap
    raise BenchmarkError("missing trial report")


def interval(events, field):
    if len(events) < 2:
        return None, None
    span = events[-1][field] - events[0][field]
    return span, round((len(events) - 1) * SIZE * 8 * 1e9 / span, 3) if span > 0 else None


def summarize(group, tx, rx, cap):
    transport, rate = GRID[group]
    offered = [event for event in tx if event["sent"]]
    good = {}
    for event in rx:
        if event["result"] == "ok":
            good.setdefault(event["seq"], event)
    missing = sorted(set(range(FRAMES)) - good.keys())
    duplicates = sum(event["duplicate"] for event in rx)
    corrupt = sum(event["result"] == "corrupt" for event in rx)
    rejected = sum(event["result"] not in ("ok", "corrupt") for event in rx)
    tx_span, tx_bps = interval(offered, "tx_ns")
    rx_span, rx_bps = interval(list(good.values()), "rx_ns")
    complete = (cap is False and len(offered) == FRAMES and not missing
                and not duplicates and not corrupt and not rejected
                and tx_bps is not None and rx_bps is not None)
    return dict(topology=TOPOLOGY, group=group, transport=transport, target_application_bps=rate,
                status="ok" if complete else "partial", report_verified=cap is not None,
                rx_cap_hit=cap, frame_application_bytes=SIZE, expected_frames=FRAMES,
                tx_attempted=len(tx), tx_sent=len(offered),
                tx_application_bytes=len(offered) * SIZE,
                tx_io_bytes_known=sum(event["io_bytes"] or 0 for event in tx),
                rx_events=len(rx), rx_good_unique=len(good),
                rx_good_unique_application_bytes=len(good) * SIZE,
                rx_io_bytes_observed=sum(event["io_bytes"] for event in rx),
                rx_duplicate=duplicates, rx_corrupt=corrupt, rx_rejected=rejected,
                rx_missing_count=len(missing), rx_missing_seq=" ".join(map(str, missing)),
                tx_span_ns=tx_span, tx_observed_application_bps=tx_bps,
                rx_span_ns=rx_span, rx_observed_goodput_bps=rx_bps)


def run(args, key):
    args.output.mkdir(mode=0o700)
    deadline = time.monotonic() + WINDOW
    tx = [[] for _ in GRID]
    rx = [[] for _ in GRID]
    caps = [None] * len(GRID)
    sid, error, finished = None, None, False
    with (args.output / "pi_verified.jsonl").open("x", encoding="ascii") as evidence:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp, \
                    socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                tcp.bind((args.bind, 0))
                udp.bind((args.bind, 0))
                udp.connect((args.host, args.port))
                tcp.settimeout(min(IO_TIMEOUT, remaining(deadline)))
                tcp.connect((args.host, args.port))
                tcp.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                client_nonce = os.urandom(16).hex()
                send_control(tcp, key, CLIENT, fields("open", client_nonce=client_nonce), deadline)
                challenge, _ = pi_record(tcp, key, evidence, deadline)
                session = nonce(challenge.get("session"))
                require(challenge == fields("challenge", session=session.hex(),
                                            client_nonce=client_nonce), "unexpected challenge")
                sid = session.hex()
                send_control(tcp, key, CLIENT, fields("hello", session=sid,
                                                      udp_port=udp.getsockname()[1]), deadline)
                for group, (transport, rate) in enumerate(GRID):
                    trial_deadline = min(deadline, time.monotonic() + TRIAL_TIMEOUT)
                    send_control(tcp, key, CLIENT, fields("begin", session=sid, group=group,
                                                         transport=transport, target_bps=rate), trial_deadline)
                    ready, _ = pi_record(tcp, key, evidence, trial_deadline)
                    require(ready == fields("ready", session=sid, group=group), "unexpected trial ready")
                    transmit(tcp, udp, key, session, group, transport, rate, trial_deadline, tx[group])
                    send_control(tcp, key, CLIENT, fields("end", session=sid, group=group),
                                 trial_deadline)
                    caps[group] = collect(tcp, key, sid, group, evidence, trial_deadline, rx[group])
                    evidence.flush()
                send_control(tcp, key, CLIENT, fields("finish", session=sid, groups=len(GRID)), deadline)
                final, _ = pi_record(tcp, key, evidence, deadline)
                require(final == fields("finished", session=sid, groups=len(GRID)),
                        "missing final completion evidence")
                finished = True
        except (BenchmarkError, OSError, KeyboardInterrupt) as exc:
            error = str(exc) or type(exc).__name__

    rows = [summarize(group, tx[group], rx[group], caps[group]) for group in range(len(GRID))]
    complete = finished and all(row["status"] == "ok" for row in rows)
    with (args.output / "mac_tx.jsonl").open("x", encoding="ascii") as f:
        for events in tx:
            for event in events:
                line(f, event)
    with (args.output / "summary.csv").open("x", encoding="ascii", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    status = "ok" if complete else "partial"
    with (args.output / "run.json").open("x", encoding="ascii") as f:
        line(f, dict(topology=TOPOLOGY, schema=1, session=sid, mac=args.bind, pi=args.host,
                     port=args.port, status=status, finished_verified=finished,
                     groups_ok=sum(row["status"] == "ok" for row in rows),
                     groups_total=len(GRID), error=error))
    print(f"{TOPOLOGY}: {status}; archive: {args.output}", flush=True)
    return 0 if complete else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    server, client = commands.add_parser("serve"), commands.add_parser("run")
    for command in (server, client):
        command.add_argument("--bind", type=ipv4, required=True)
        command.add_argument("--port", type=int, required=True)
        command.add_argument("--token-file", required=True, type=Path)
    server.add_argument("--peer", type=ipv4, required=True)
    server.add_argument("--seconds", type=int, required=True)
    client.add_argument("--host", type=ipv4, required=True)
    client.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be 1024..65535")
    if args.command == "serve" and not 1 <= args.seconds <= WINDOW:
        parser.error(f"--seconds must be 1..{WINDOW}")
    try:
        key = token(args.token_file)
        return serve(args, key) if args.command == "serve" else run(args, key)
    except (BenchmarkError, OSError, KeyboardInterrupt) as exc:
        print(f"{args.command}: {str(exc) or type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
