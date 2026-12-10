"""Bounded HTTP CONNECT proxy. Inspect ClientHello and relay TLS unchanged."""

import hashlib
import ipaddress
import os
from pathlib import Path
import re
import selectors
import socket
import socketserver
import threading
import time

CONFIG = Path("/etc/agent-compass-vm/egress/allowlist")
LISTEN = ("127.0.0.1", 3128)
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN = re.compile(rf"(?:{LABEL}\.)+{LABEL}")
LIMIT = 65536


def load_allowlist(raw):
    result = {}
    for line in raw.decode("ascii").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, destination = line.split()
        addr = ipaddress.IPv4Address(destination)
        if (len(name) > 253 or not DOMAIN.fullmatch(name) or name.split(".")[-1].isdigit()
                or name in result or not addr.is_global or addr.is_multicast
                or addr in ipaddress.IPv4Network("192.0.0.0/24")):
            raise ValueError("invalid allowlist entry")
        result[name] = str(addr)
    if not 1 <= len(result) <= 16:
        raise ValueError("expected 1 to 16 reviewed hosts")
    return result


def connect_host(header, allowed):
    request, *fields = header.split(b"\r\n")
    method, authority, version = request.decode("ascii").split(" ")
    host, port = authority.split(":")
    host = host.lower()
    if method != "CONNECT" or port != "443" or version not in {"HTTP/1.0", "HTTP/1.1"}:
        raise ValueError("CONNECT on 443 required")
    if host not in allowed:
        raise ValueError("destination denied")
    for field in fields:
        name, _, value = field.partition(b":")
        if not re.fullmatch(rb"[A-Za-z0-9-]+", name):
            raise ValueError("invalid header")
        if name.lower() in {b"transfer-encoding", b"content-length"}:
            raise ValueError("CONNECT body denied")
        if name.lower() == b"host" and value.strip().lower() != authority.lower().encode("ascii"):
            raise ValueError("authority mismatch")
    return host


def vector(data, start, width):
    if start + width > len(data):
        raise ValueError("truncated TLS field")
    end = start + width + int.from_bytes(data[start:start + width], "big")
    if end > len(data):
        raise ValueError("truncated TLS vector")
    return data[start + width:end], end


def server_name(hello):
    if len(hello) < 34 or hello[0] != 3:
        raise ValueError("invalid ClientHello")
    _, offset = vector(hello, 34, 1)
    _, offset = vector(hello, offset, 2)
    _, offset = vector(hello, offset, 1)
    extensions, end = vector(hello, offset, 2)
    if end != len(hello):
        raise ValueError("invalid ClientHello")
    seen = set()
    name = None
    offset = 0
    while offset < len(extensions):
        kind = extensions[offset:offset + 2]
        data, offset = vector(extensions, offset + 2, 2)
        if kind in seen or kind == b"\xfe\x0d":
            raise ValueError("duplicate TLS extension or ECH")
        seen.add(kind)
        if kind == b"\0\0":
            names, end = vector(data, 0, 2)
            if end != len(data) or names[:1] != b"\0":
                raise ValueError("invalid SNI")
            label, end = vector(names, 1, 2)
            if end != len(names):
                raise ValueError("multiple SNI names")
            name = label.decode("ascii").lower()
    return name


class Reader:
    def __init__(self, client):
        self.client = client
        self.buffer = bytearray()
        self.deadline = time.monotonic() + 10

    def read_more(self):
        self.client.settimeout(max(0.001, self.deadline - time.monotonic()))
        data = self.client.recv(min(4096, LIMIT - len(self.buffer)))
        if not data or time.monotonic() >= self.deadline:
            raise ValueError("incomplete request")
        self.buffer.extend(data)

    def take(self, size):
        while len(self.buffer) < size:
            self.read_more()
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data

    def header(self):
        while b"\r\n\r\n" not in self.buffer:
            self.read_more()
        return self.take(self.buffer.index(b"\r\n\r\n") + 4)[:-4]

    def client_hello(self):
        wire = bytearray()
        handshake = bytearray()
        while len(wire) < LIMIT:
            header = self.take(5)
            size = int.from_bytes(header[3:], "big")
            if header[:2] != b"\x16\x03" or not 0 < size <= 16384:
                break
            payload = self.take(size)
            wire.extend(header + payload)
            handshake.extend(payload)
            if len(handshake) >= 4:
                end = 4 + int.from_bytes(handshake[1:4], "big")
                if handshake[0] != 1 or end > LIMIT:
                    break
                if len(handshake) >= end:
                    return bytes(wire), server_name(bytes(handshake[4:end]))
        raise ValueError("ClientHello required")


def relay(client, upstream):
    with selectors.DefaultSelector() as selector:
        for source, target in ((client, upstream), (upstream, client)):
            source.settimeout(10)
            selector.register(source, selectors.EVENT_READ, target)
        deadline = time.monotonic() + 150
        while selector.get_map() and time.monotonic() < deadline:
            events = selector.select(min(10, deadline - time.monotonic()))
            for key, _ in events:
                data = key.fileobj.recv(16384)
                if data:
                    key.data.sendall(data)
                else:
                    selector.unregister(key.fileobj)
                    key.data.shutdown(socket.SHUT_WR)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        client = self.request
        try:
            if hashlib.sha256(CONFIG.read_bytes()).digest() != self.server.config_hash:
                raise ValueError("configuration changed")
            reader = Reader(client)
            host = connect_host(reader.header(), self.server.allowed)
        except (ValueError, OSError):
            try:
                client.settimeout(1)
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return
        try:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            hello, sni = reader.client_hello()
            if sni != host:
                return
            # Use the reviewed numeric address directly; no resolver or second lookup.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as upstream:
                upstream.settimeout(5)
                upstream.connect((self.server.allowed[host], 443))
                upstream.sendall(hello + reader.buffer)
                relay(client, upstream)
        except (ValueError, OSError):
            return


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    slots = threading.BoundedSemaphore(16)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


def main():
    raw = CONFIG.read_bytes()
    with Server(LISTEN, Handler) as server:
        server.allowed = load_allowlist(raw)
        server.config_hash = hashlib.sha256(raw).digest()
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
            address = os.environ["NOTIFY_SOCKET"]
            status = b"READY=1\nSTATUS=allowlist-sha256 " + server.config_hash.hex().encode("ascii")
            notify.sendto(status, "\0" + address[1:] if address.startswith("@") else address)
        server.serve_forever()


if __name__ == "__main__":
    main()
