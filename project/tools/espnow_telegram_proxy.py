#!/usr/bin/env python3
"""Restricted opaque Telegram HTTPS tunnel for the directly attached Pi.

No TLS termination, credentials, payload logging, routing or DNS configuration.
Only one source address and api.telegram.org:443 are accepted.
"""
import argparse
import ipaddress
import logging
import select
import socket
import socketserver
import threading
import time

TARGET = "api.telegram.org:443"
MAX_HEADER = 8192
MAX_BUFFER = 128 * 1024


def parse_connect(header):
    if len(header) > MAX_HEADER or not header.endswith(b"\r\n\r\n"):
        raise ValueError("Invalid header")
    try:
        lines = header[:-4].decode("ascii").split("\r\n")
    except UnicodeError:
        raise ValueError("Invalid header") from None
    request = lines[0].split(" ")
    if len(request) != 3 or request[0] != "CONNECT" or request[1] != TARGET or request[2] not in ("HTTP/1.0", "HTTP/1.1"):
        raise ValueError("Forbidden target")
    seen = set()
    for line in lines[1:]:
        if not line or line[0].isspace() or ":" not in line:
            raise ValueError("Invalid header")
        key, value = line.split(":", 1)
        key, value = key.lower(), value.strip()
        if key in seen or key not in {"host", "connection", "proxy-connection"}:
            raise ValueError("Unsupported header")
        seen.add(key)
        if key == "host" and value != TARGET:
            raise ValueError("Host mismatch")
        if key != "host" and value.lower() not in {"close", "keep-alive"}:
            raise ValueError("Unsupported connection mode")
    return "api.telegram.org", 443


def relay(client, upstream, initial=b"", idle_timeout=90):
    """Bounded output buffers provide backpressure in both directions."""
    sockets = (client, upstream)
    peers = {client: upstream, upstream: client}
    pending = {client: bytearray(), upstream: bytearray(initial)}
    readable = set(sockets)
    write_shutdown = set()
    for item in sockets:
        item.setblocking(False)
    last_activity = time.monotonic()
    while readable or any(pending.values()):
        reads = [item for item in readable if len(pending[peers[item]]) < MAX_BUFFER]
        writes = [item for item in sockets if pending[item]]
        if not reads and not writes:
            break
        ready_read, ready_write, bad = select.select(reads, writes, sockets, 1)
        if bad or time.monotonic() - last_activity > idle_timeout:
            break
        for item in ready_write:
            try:
                count = item.send(pending[item])
            except (BlockingIOError, InterruptedError):
                continue
            if count <= 0:
                return
            del pending[item][:count]
            last_activity = time.monotonic()
        for item in ready_read:
            try:
                data = item.recv(min(16384, MAX_BUFFER - len(pending[peers[item]])))
            except (BlockingIOError, InterruptedError):
                continue
            if data:
                pending[peers[item]].extend(data)
                last_activity = time.monotonic()
            else:
                readable.discard(item)
        for item in sockets:
            if peers[item] not in readable and not pending[item] and item not in write_shutdown:
                try:
                    item.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                write_shutdown.add(item)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        upstream = None
        try:
            self.request.settimeout(5)
            received = bytearray()
            deadline = time.monotonic() + 5
            while b"\r\n\r\n" not in received:
                if len(received) >= MAX_HEADER or time.monotonic() >= deadline:
                    raise ValueError("Header limit")
                part = self.request.recv(min(1024, MAX_HEADER - len(received)))
                if not part:
                    return
                received.extend(part)
            header, initial = bytes(received).split(b"\r\n\r\n", 1)
            target = parse_connect(header + b"\r\n\r\n")
            upstream = socket.create_connection(target, timeout=8)
            self.request.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            relay(self.request, upstream, initial)
        except ValueError:
            try:
                self.request.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
        except Exception as error:
            # Exception details can contain caller data; log only the class.
            logging.warning("tunnel_closed %s", type(error).__name__)
        finally:
            if upstream:
                upstream.close()


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, source, connection_limit=8):
        self.source = source
        self.slots = threading.BoundedSemaphore(connection_limit)
        super().__init__(address, Handler)

    def verify_request(self, request, client_address):
        return client_address[0] == self.source

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Busy\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # Suppress socketserver's exception traceback and request representation.
        logging.warning("tunnel_worker_failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="192.168.1.10")
    parser.add_argument("--port", type=int, default=18443)
    parser.add_argument("--allow-source", default="192.168.1.20")
    args = parser.parse_args()
    ipaddress.IPv4Address(args.bind)
    ipaddress.IPv4Address(args.allow_source)
    if not 1 <= args.port <= 65535:
        parser.error("Invalid port")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    with Server((args.bind, args.port), args.allow_source) as server:
        logging.info("restricted_telegram_tunnel_ready")
        server.serve_forever(poll_interval=.5)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as error:
        print("Tunnel startup failed: " + type(error).__name__)
        raise SystemExit(1)
