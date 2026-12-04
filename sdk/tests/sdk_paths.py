"""Locate the runtime checkout and the locked Vis test inputs."""

import os
from pathlib import Path

SDK = Path(__file__).resolve().parents[1]
RUNTIME = SDK.parent
VIS = Path(os.environ.get("VIS_SDK_TEST_INPUTS", RUNTIME / "target/vis-sdk-inputs"))
CONTRACT = VIS / "packages/vis-contract/resources/vis-contract"
