"""Session descriptors, audit policy and network-off asyncio wakeup."""

import io
import os
import sys

from session_policy import Policy


def control_pipes():
    """Keep the protocol handles away from guest standard I/O."""
    reader = os.fdopen(os.dup(0), "rb")
    writer = os.fdopen(os.dup(1), "wb")
    empty, end = os.pipe()
    os.close(end)
    try:
        os.dup2(empty, 0)
        # Native writes to stdout are diagnostics, never protocol bytes.
        os.dup2(2, 1)
    finally:
        os.close(empty)
    return reader, writer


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
