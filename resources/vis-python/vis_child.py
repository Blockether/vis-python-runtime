"""Run one session on the system interpreter.

The audit hook gives diagnostics. It is not a security boundary; the OS jail is.
"""

import sys

_policy = None


def _audit(event, args):
    if _policy is not None:
        _policy.audit(event, args)


sys.addaudithook(_audit)


def main():
    # The worker hands us two anonymous bootstrap pipes as standard handles on
    # all platforms. Move them to private, non-inheritable fds before imports
    # or guest code can write data. Raw fd 1 output goes to the worker log.
    import os

    reader = os.fdopen(os.dup(0), "rb")
    writer = os.fdopen(os.dup(1), "wb")
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
    os.dup2(2, 1)
    guest = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, guest)
    from vis_bytecode import install

    install(guest, os.path.join(os.path.dirname(guest), "sdk"))
    from vis_child_channel import Session

    def confine(policy):
        global _policy
        _policy = policy

    Session(reader, writer, confine).run()


if __name__ == "__main__":
    main()
