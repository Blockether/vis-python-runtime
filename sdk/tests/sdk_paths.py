"""Locate the runtime checkout and the locked Vis test inputs."""

import asyncio
import os
from inspect import iscoroutine
from pathlib import Path

SDK = Path(__file__).resolve().parents[1]
RUNTIME = SDK.parent
VIS = Path(os.environ.get("VIS_SDK_TEST_INPUTS", RUNTIME / "target/vis-sdk-inputs"))
CONTRACT = VIS / "contract"


def call_example(handler, /, *args, **kwargs):
    """Run an example handler from either the locked or current Vis manual."""
    result = handler(*args, **kwargs)
    return asyncio.run(result) if iscoroutine(result) else result
