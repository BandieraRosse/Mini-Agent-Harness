"""Bounded JSON frames and mutually authenticated, loopback-only terminal links."""
import hashlib
import hmac
import json
import os
import secrets
import socket
import struct
import threading
from contextlib import suppress

LIMIT = 16 * 1024 * 1024


def _read(sock, size):
    data = bytearray()
    while len(data) < size:
        part = sock.recv(min(size - len(data), 65536))
        if not part:
            raise EOFError
        data.extend(part)
    return bytes(data)


class Channel:
    def __init__(self, sock):
        self.sock = sock
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.lock = threading.Lock()

    def send(self, kind, value=None):
        data = json.dumps([kind, value], separators=(",", ":")).encode("ascii")
        if len(data) > LIMIT:
            raise ValueError("终端消息过大")
        with self.lock:
            self.sock.sendall(struct.pack("!I", len(data)) + data)

    def receive(self):
        size, = struct.unpack("!I", _read(self.sock, 4))
        if not 0 < size <= LIMIT:
            raise ValueError("无效终端消息长度")
        frame = json.loads(_read(self.sock, size))
        if not isinstance(frame, list) or len(frame) != 2 or not isinstance(frame[0], str):
            raise ValueError("无效终端消息")
        return frame

    def close(self):
        with suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()


def _proof(key, purpose, challenge):
    return hmac.digest(key, b"miniagent-terminal-v1:" + purpose + challenge, hashlib.sha256)


def private_address(path):
    info = path.stat()
    if info.st_size > 256 or info.st_nlink != 1:
        raise ValueError("无效终端记录")
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("终端记录权限不安全")
    return json.loads(path.read_text(encoding="ascii"))


def connect(address):
    if not isinstance(address, (list, tuple)) or len(address) != 2:
        raise ValueError("无效终端地址")
    port, token = address
    if not isinstance(token, str):
        raise ValueError("无效终端地址")
    key = bytes.fromhex(token)
    if len(key) != 32 or not isinstance(port, int) or not 0 < port < 65536:
        raise ValueError("无效终端地址")
    sock = socket.create_connection(("127.0.0.1", port), timeout=3)
    try:
        nonce = secrets.token_bytes(32)
        sock.sendall(nonce)
        pair = nonce + _read(sock, 32)
        if not hmac.compare_digest(_read(sock, 32), _proof(key, b"server", pair)):
            raise ValueError("终端认证失败")
        sock.sendall(_proof(key, b"client", pair))
        return Channel(sock)
    except BaseException:
        sock.close()
        raise


class Listener:
    def __init__(self):
        self.key = secrets.token_bytes(32)
        self.sock = socket.socket()
        try:
            self.sock.bind(("127.0.0.1", 0))
            self.sock.listen(2)
            self.sock.settimeout(.1)
        except OSError:
            self.close()
            raise

    def address(self):
        return self.sock.getsockname()[1], self.key.hex()

    def accept(self):
        sock, _ = self.sock.accept()
        try:
            sock.settimeout(2)
            nonce = secrets.token_bytes(32)
            pair = _read(sock, 32) + nonce
            sock.sendall(nonce + _proof(self.key, b"server", pair))
            if not hmac.compare_digest(_read(sock, 32), _proof(self.key, b"client", pair)):
                raise ValueError("终端认证失败")
            return Channel(sock)
        except BaseException:
            sock.close()
            raise

    def close(self):
        self.sock.close()
