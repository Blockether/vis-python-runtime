"""Connect the extension peer to the host's local socket."""

import os
import socket

_WINDOWS_AF_UNIX = 1


def connect_control(path):
    family = getattr(socket, "AF_UNIX", None)
    if family is None and os.name != "nt":
        raise OSError("This Python does not support Unix sockets.")
    # WinSock supports AF_UNIX even when Python 3.12 on Windows does not name it.
    control = socket.socket(
        _WINDOWS_AF_UNIX if family is None else family, socket.SOCK_STREAM
    )
    try:
        if family is None:
            _connect_windows(control, path)
        else:
            control.connect(path)
    except BaseException:
        control.close()
        raise
    return control


def _connect_windows(control, path):
    import ctypes
    import struct

    # Like uds_windows, pass a UTF-8 filesystem path in sockaddr_un.
    encoded = path.encode("utf-8")
    if not 0 < len(encoded) < 108 or b"\0" in encoded:
        raise OSError(
            "The control socket path must use 1 to 107 UTF-8 bytes without NUL."
        )
    address = struct.pack("=H", _WINDOWS_AF_UNIX) + encoded + b"\0"
    winsock = ctypes.WinDLL("ws2_32.dll")
    connect = winsock.connect
    connect.argtypes = (ctypes.c_size_t, ctypes.c_char_p, ctypes.c_int)
    connect.restype = ctypes.c_int
    if connect(control.fileno(), address, len(address)) != 0:
        raise ctypes.WinError(winsock.WSAGetLastError())
