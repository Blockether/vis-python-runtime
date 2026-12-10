"""Compile the session code loaded before hello for this interpreter."""

import os
import py_compile
import sys
from pathlib import Path

STARTUP_MODULES = (
    "sdk/blockether/vis/__init__.py",
    "sdk/blockether/vis/_binding.py",
    "sdk/blockether/vis/_contracts.py",
    "sdk/blockether/vis/errors.py",
    "vis-python/auto_imports.py",
    "vis-python/tls_policy.py",
    "vis-python/vis_child_channel.py",
    "vis-python/vis_child_policy.py",
    "vis-python/vis_code.py",
    "vis-python/vis_error_hint.py",
    "vis-python/vis_records.py",
    "vis-python/vis_runtime.py",
    "vis-python/vis_session.py",
    "vis-python/vis_session_sdk.py",
)


def main(package):
    # The sandbox runs in session globals and needs its own builtin rewrite.
    os.environ.pop("VIS_PYTHON_SANDBOX_MODULE", None)
    sources = package / "vis-python"
    sys.path.insert(0, str(sources))
    # Keep the loader itself source-only, even when refreshing an existing package.
    from vis_bytecode import install

    install(sources, package / "sdk")
    import vis_runtime

    vis_runtime.ship_code(sources)
    for module in STARTUP_MODULES:
        py_compile.compile(
            str(package / module),
            dfile=module,
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
