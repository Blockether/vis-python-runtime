"""Run the interpreter CLI inside the package jail."""

import os
import platform
import sys


def run(args):
    """Run a command with the same jail, directory, streams, and exit status."""
    # The distribution can send version requests with legacy options in front.
    args = list(args)
    options = iter(args)
    has_legacy_options = False
    for option in options:
        if option in {"-V", "--version"}:
            print("Python " + platform.python_version())
            return 0
        if option == "--env":
            has_legacy_options = True
            next(options, None)
        elif option in {"--shared", "--no-network", "--no-env"} or option.startswith("--env="):
            has_legacy_options = True
        else:
            break
    if has_legacy_options:
        print("Use the legacy alias for these options.", file=sys.stderr)
        return 2
    if args and args[0] == "uv":
        print("Use the legacy alias to run uv.", file=sys.stderr)
        return 2
    try:
        # Do not read interpreter settings from the environment or user site.
        os.execv(sys.executable, [sys.executable, "-B", "-E", "-s", *args])
    except OSError as error:
        print(f"Cannot start the packaged interpreter: {error.strerror}", file=sys.stderr)
        return 1
