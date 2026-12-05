"""Send typed access requests for supported loose-extension operations."""

import ipaddress
import os
import re
import socket
import sys
from contextlib import contextmanager, nullcontext
from threading import get_ident

from vis_extension_dependencies import Fault

_EXEC_EVENTS = frozenset({"subprocess.Popen", "os.exec", "os.posix_spawn"})
_EXEC = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,127}")
_DNS = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def executable_name(value):
    if type(value) is bytes:
        value = os.fsdecode(value)
    if type(value) is str:
        name = os.path.basename(value)
        if _EXEC.fullmatch(name):
            return name
    return None


def connection_name(address):
    if type(address) is not tuple or len(address) not in (2, 4):
        return None
    host, port = address[:2]
    if type(host) is not str or type(port) is not int or not 1 <= port <= 65535:
        return None
    if not 1 <= len(host) <= 254 or not host.isascii() or "%" in host:
        return None
    if len(address) == 4 and address[3] != 0:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        host = host.removesuffix(".").lower()
        if not host or len(host) > 253 or not all(
            _DNS.fullmatch(label) for label in host.split(".")
        ):
            return None
    else:
        host = f"[{ip}]" if ip.version == 6 else str(ip)
    return f"{host}:{port}"


class AccessRequests:
    """The operating-system jail remains the authority for all operations."""

    def __init__(self):
        self._active = None
        sys.addaudithook(self._audit)

    @contextmanager
    def activate(self, extension, call, exchange):
        parent = self._active
        self._active = (get_ident(), extension, call, exchange)
        try:
            yield
        finally:
            self._active = parent

    def _audit(self, event, args):
        if event in _EXEC_EVENTS:
            kind = "exec"
            name = executable_name(args[0]) if args else None
        elif event == "socket.connect" and len(args) == 2:
            sock, address = args
            if getattr(sock, "family", None) not in (socket.AF_INET, socket.AF_INET6):
                return
            kind = "network"
            name = connection_name(address)
        else:
            return
        active = self._active
        if name is None or active is None or active[0] != get_ident():
            raise Fault("access-denied", "This operation needs an active call and a valid access identity.")
        _, extension, call, exchange = active
        reply = exchange(call, "access-request", {"extension": extension, "kind": kind, "name": name})
        if not isinstance(reply, dict) or reply.get("is_approved") is not True:
            raise Fault("access-denied", "Approve the access request before retrying this operation.")


def active_access(requests, extension, call, exchange):
    if requests is None:
        return nullcontext()
    return requests.activate(extension, call, exchange)
