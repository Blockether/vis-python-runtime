"""Commands that need only the confined runtime package."""

import platform
import sys


def run(args):
    """Print the interpreter version and return its exit status."""
    options = iter(args)
    for option in options:
        if option in {"-V", "--version"}:
            print("Python " + platform.python_version())
            return 0
        if option == "--env":
            next(options, None)
        elif option not in {"--shared", "--no-network", "--no-env"} and not option.startswith("--env="):
            break
    print("Only -V and --version are available in the runtime package CLI.", file=sys.stderr)
    return 2
