# vis-python-runtime

The Python runtime for [Vis](https://github.com/Blockether/vis) needs system
Python 3.12 or newer. Session v1 uses a Rust worker; v2 launches Python directly.
Vis picks an interpreter, or you can set `runtime_settings.python.interpreter`
to its absolute path. Install pip for that Python if you use extensions with
locked dependencies.

[Releases](https://github.com/Blockether/vis-python-runtime/releases) ship
session packages for Linux x64 and arm64, macOS arm64, and Windows x64 and arm64.
They do not include Python. Linux packages target glibc 2.35 or newer.

Build a local package with Rust and Python on `PATH`:

```sh
mkdir -p target
python build-package.py macos-arm64 target/session-package
cargo test --locked -j2 --manifest-path native/session-worker/Cargo.toml
```

Use the platform of your build host in place of `macos-arm64` as needed.
The default build still uses v1. For a test build, use `--session-v2` to
keep the v1 extension and CLI under `extension/`, or `--session-v2-only`
to omit them and the SDK. Neither v2 build needs Rust or bundles Python.
The v2 session is not enabled on Windows or on current gateway pins.

V2 uses native `asyncio` and a fresh loop for each block. `gather` preserves
argument order and cancels and drains its calls on failure. Waiting Python
can be interrupted in place; a CPU stall needs the host to retire the peer.
Checkpoints hold data, not code. They do not preserve shared object identity.

Test or time the direct peer with the Vis contract fixtures:

```sh
export VIS_CONTRACT_DIR=../vis/contract
python build-package.py --session-v2 macos-arm64 target/session-v2
python -B -m unittest discover -s test -p session_v2_test.py
python -B bench/session_v2.py target/session-v2/vis-python/session_peer.py
```

See the [Python SDK](sdk/README.md) to write extensions or use the Vis API.
Run `scripts/check-tla` to check the [TLA+ models](resources/tla/).

[MIT license](LICENSE).
