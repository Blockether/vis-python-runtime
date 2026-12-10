"""Private Unix channel, bulk stream, and network-off asyncio wakeup."""

import asyncio
import hashlib
import io
import os
import socket
import sys

from vis_child_policy import Policy


class WakeupPipe(io.FileIO):
    recv = io.FileIO.read
    send = io.FileIO.write

    def fileno(self):
        return -1 if self.closed else super().fileno()


class Loop(asyncio.SelectorEventLoop):
    # Use CPython's selector loop, with a pipe in place of its socketpair. The
    # jail can deny creation of all sockets except the private peer transport.
    def _make_self_pipe(self):
        rd, wr = os.pipe()
        os.set_blocking(rd, False)
        os.set_blocking(wr, False)
        self._ssock = WakeupPipe(rd, "rb")
        self._csock = WakeupPipe(wr, "wb")
        self._internal_fds += 1
        self._add_reader(rd, self._read_from_self)


def connect(path):
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.settimeout(4)
        sock.connect(path)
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
        if event.startswith("socket.") and getattr(self.policy.local, "bulk", False):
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
