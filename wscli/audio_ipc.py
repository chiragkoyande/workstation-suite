"""Tiny binary-framed Unix socket IPC shared by Khonshu and its audio ML worker."""
from __future__ import annotations

import json
import socket
import struct

_HDR = struct.Struct("!II")


def recv_exact(sock: socket.socket, size: int) -> bytes:
    """Read *size* bytes from *sock*, returning short bytes only on EOF."""
    if size <= 0:
        return b""
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def send_msg(sock: socket.socket, header: dict, payload: bytes = b"") -> None:
    """Send a JSON header and optional binary payload over *sock*."""
    hdr_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
    sock.sendall(_HDR.pack(len(hdr_bytes), len(payload)) + hdr_bytes + payload)


def recv_msg(sock: socket.socket) -> tuple[dict, bytes]:
    """Receive one (header_dict, payload_bytes) message from *sock*."""
    prefix = recv_exact(sock, _HDR.size)
    if len(prefix) < _HDR.size:
        raise EOFError("socket closed")
    hdr_len, payload_len = _HDR.unpack(prefix)
    if hdr_len > 1_048_576 or payload_len > 64_000_000:
        raise ValueError(f"oversized IPC frame: hdr={hdr_len}, payload={payload_len}")
    hdr_bytes = recv_exact(sock, hdr_len)
    if len(hdr_bytes) < hdr_len:
        raise EOFError("truncated header")
    payload = recv_exact(sock, payload_len)
    if len(payload) < payload_len:
        raise EOFError("truncated payload")
    return json.loads(hdr_bytes.decode("utf-8")), payload


def rpc(sock_path: str, header: dict, payload: bytes = b"",
        timeout: float = 30.0) -> tuple[dict, bytes]:
    """One-shot request/response RPC over a Unix domain socket."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(sock_path)
        send_msg(sock, header, payload)
        return recv_msg(sock)
