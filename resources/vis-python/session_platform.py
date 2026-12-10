"""Private Unix channel, bulk stream, and network-off asyncio wakeup."""

import io
import os
import select
import socket
import struct
import sys

from session_policy import Policy

WINDOWS = os.name == "nt"
WINDOWS_AF_UNIX = 1
CONNECT_TIMEOUT = 4
SEND_FLAGS = 0 if WINDOWS else socket.MSG_DONTWAIT
_WINSOCK_CALLS = ()

if WINDOWS and not hasattr(socket, "AF_UNIX"):
    import ctypes

    # Load the fixed Winsock functions before installing the guest audit hook.
    _winsock = ctypes.WinDLL("ws2_32.dll")
    _ws_connect = _winsock.connect
    _ws_connect.argtypes = (ctypes.c_size_t, ctypes.c_char_p, ctypes.c_int)
    _ws_connect.restype = ctypes.c_int
    _ws_last_error = _winsock.WSAGetLastError
    _ws_last_error.argtypes = ()
    _ws_last_error.restype = ctypes.c_int
    _WINSOCK_CALLS = tuple(
        ctypes.cast(function, ctypes.c_void_p).value
        for function in (_ws_connect, _ws_last_error)
    )


def _connect_windows(sock, path):
    # Match the UTF-8 filesystem sockaddr_un that uds_windows uses.
    encoded = os.fsencode(path)
    if not 0 < len(encoded) < 108 or b"\0" in encoded:
        raise OSError("The control socket path must use 1 to 107 bytes without NUL.")
    address = struct.pack("=H", WINDOWS_AF_UNIX) + encoded + b"\0"
    if _ws_connect(sock.fileno(), address, len(address)) == 0:
        return
    error = _ws_last_error()
    if error != 10035:  # WSAEWOULDBLOCK: settimeout made the socket nonblocking.
        raise ctypes.WinError(error)
    _, writable, failed = select.select([], [sock], [sock], CONNECT_TIMEOUT)
    if not writable and not failed:
        raise TimeoutError("Control socket connection stalled.")
    error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
    if error:
        raise ctypes.WinError(error)
    if not writable:
        raise OSError("Control socket connection failed.")


class WakeupPipe(io.FileIO):
    recv = io.FileIO.read
    send = io.FileIO.write

    def fileno(self):
        return -1 if self.closed else super().fileno()


def connect(path):
    family = getattr(socket, "AF_UNIX", None)
    if family is None and not WINDOWS:
        raise OSError("This Python does not support Unix sockets.")
    sock = socket.socket(
        WINDOWS_AF_UNIX if family is None else family, socket.SOCK_STREAM
    )
    try:
        sock.settimeout(CONNECT_TIMEOUT)
        if family is None:
            _connect_windows(sock, path)
        else:
            sock.connect(path)
    except BaseException:
        sock.close()
        raise
    return sock


class ControlInput(io.RawIOBase):
    def __init__(self, sock):
        self.sock = sock

    def readable(self):
        return True

    def readinto(self, buffer):
        while True:
            try:
                return self.sock.recv_into(buffer)
            except BlockingIOError:
                select.select([self.sock], [], [])
            except ConnectionResetError:
                return 0


def control_reader(sock):
    # Winsock has no per-send MSG_DONTWAIT; keep the socket nonblocking and
    # wait for reads separately. No reader/writer changes the other's timeout.
    if WINDOWS:
        return io.BufferedReader(ControlInput(sock))
    return sock.makefile("rb")


def connect_control(path):
    sock = connect(path)
    try:
        sock.setblocking(not WINDOWS)
        if hasattr(socket, "SO_NOSIGPIPE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_NOSIGPIPE, 1)
    except BaseException:
        sock.close()
        raise
    return sock


class Platform:
    def __init__(self, path, scratch, root):
        self.path = path
        self.scratch = scratch
        self.root = root
        self.policy = Policy(root, scratch, {})
        self.policy.install_thread_cap()
        self.policy.install_scan_budget()
        sys.addaudithook(self.audit)

    def grants(self, context):
        roots = context.get("access", {}).get(
            "filesystem_roots", context.get("filesystem_roots", [])
        )
        if type(roots) is not list:
            raise ValueError("Invalid filesystem roots.")
        grants = {"read": [], "write": []}
        for entry in roots:
            if entry["mode"] == "read-only":
                grants["read"].append(entry["path"])
            elif entry["mode"] == "read-write":
                grants["write"].append(entry["path"])
            else:
                raise ValueError("Unknown filesystem root mode.")
        checked = Policy(self.root, self.scratch, grants)
        return checked.read, checked.write

    def audit(self, event, args):
        if getattr(self.policy.local, "bulk", False):
            if event.startswith("socket."):
                return
            if event == "ctypes.call_function" and args[0] in _WINSOCK_CALLS:
                return
        self.policy.audit(event, args)

    def open_bulk(self, token):
        self.policy.local.bulk = True
        try:
            sock = connect(self.path)
        finally:
            self.policy.local.bulk = False
        try:
            sock.sendall(token.encode("ascii") + b"\n")
        except BaseException:
            sock.close()
            raise
        return sock

    def receive(self, source):
        import hashlib

        expected = source["bytes"]
        data = bytearray()
        digest = hashlib.sha256()
        with self.open_bulk(source["token"]) as sock:
            while chunk := sock.recv(min(65536, expected - len(data) + 1)):
                if len(data) + len(chunk) > expected:
                    raise ValueError("Bulk stream exceeds its sealed size.")
                digest.update(chunk)
                data.extend(chunk)
        if len(data) != expected or digest.hexdigest() != source["sha256"]:
            raise ValueError("Bulk stream does not match its seal.")
        return data

    def send(self, sink, chunks):
        remaining = sink["max_bytes"]
        with self.open_bulk(sink["token"]) as sock:
            for chunk in chunks:
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("State exceeds the capture limit.")
                sock.sendall(chunk)
            sock.shutdown(socket.SHUT_WR)
