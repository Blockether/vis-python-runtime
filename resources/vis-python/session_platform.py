"""Session descriptors, audit policy and network-off asyncio wakeup."""

import io
import sys

from session_policy import Policy

MODES = {"read-only": "read", "read-write": "write"}


class WakeupPipe(io.FileIO):
    recv = io.FileIO.read
    send = io.FileIO.write

    def fileno(self):
        return -1 if self.closed else super().fileno()


class Platform:
    def __init__(self, scratch, root):
        self.scratch = scratch
        self.root = root
        self.policy = Policy(root, scratch, {})
        self.policy.install_thread_cap()
        self.policy.install_scan_budget()
        sys.addaudithook(self.policy.audit)

    def grants(self, context):
        """Grant the roots the access map names, and no others.

        The root name is the key of both maps. A root the access map never
        names stays ungranted; an unknown mode or a name the roots do not carry
        fails the configure, so a bad context grants nothing.
        """
        filesystem = context.get("filesystem") or {}
        session = context.get("session") or {}
        if type(filesystem) is not dict or type(session) is not dict:
            raise ValueError("Supply a filesystem and a session object.")
        roots = filesystem.get("roots") or {}
        access = session.get("access") or {}
        if type(roots) is not dict or type(access) is not dict:
            raise ValueError("Supply filesystem roots keyed by name.")
        modes = access.get("filesystem") or {}
        if type(modes) is not dict:
            raise ValueError("Supply filesystem access keyed by root name.")
        grants = {"read": [], "write": []}
        for name, mode in modes.items():
            if mode not in MODES:
                raise ValueError(f"Unknown filesystem root mode: {mode!r}.")
            if name not in roots:
                raise ValueError(f"The access map names no filesystem root {name!r}.")
            row = roots[name]
            if type(row) is not dict or "path" not in row:
                raise ValueError(f"The filesystem root {name!r} needs a path.")
            if "name" in row or "mode" in row:
                raise ValueError(
                    "A root takes its name and mode from the key and the access map."
                )
            grants[MODES[mode]].append(row["path"])
        checked = Policy(self.root, self.scratch, grants)
        return checked.read, checked.write
