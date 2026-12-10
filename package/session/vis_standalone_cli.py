"""Run the interpreter CLI inside the package jail."""

import os
import subprocess
import sys


def run(args):
    """Run a command with the same jail, directory, streams, and exit status."""
    # Do not read interpreter settings from the environment or user site.
    command = [sys.executable, "-B", "-E", "-s", *args]
    try:
        if os.name == "nt":
            # The Windows execv does not quote arguments with spaces.
            return subprocess.call(command)
        os.execv(sys.executable, command)
    except OSError as error:
        print(f"Cannot start the selected Python: {error.strerror}", file=sys.stderr)
        return 1
