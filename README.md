# vis-python-runtime

Python for [Vis](https://github.com/Blockether/vis). The runtime is the
language only: it runs session code, keeps the session variables, shows values
and binds Vis tools as awaitable Python functions. Vis starts, confines,
interrupts and stops the Python process.

It needs system Python 3.12 or newer. Vis picks an interpreter, or you can set
`runtime_settings.python.interpreter` to its absolute path. Install pip for
that Python if you use extensions with locked dependencies.

[Releases](https://github.com/Blockether/vis-python-runtime/releases) ship
session packages for Linux x64 and arm64, macOS arm64, and Windows x64 and arm64.
They do not include Python. Linux packages target glibc 2.35 or newer.

Build a local package with Rust and Python on `PATH`:

```sh
mkdir -p target
python build-package.py macos-arm64 target/session-package
cargo test --locked -j2 --manifest-path native/session-worker/Cargo.toml
```

Use the platform of your build host in place of `macos-arm64`. Rust builds the
session worker in `native/`. It goes away when Vis supervises Python itself.

See the [Python SDK](sdk/README.md) to write extensions or use the Vis API.
Run `scripts/check-tla` to check the [TLA+ models](resources/tla/).

[MIT license](LICENSE).
