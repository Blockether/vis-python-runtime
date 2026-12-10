# Native session worker

`session-worker/` speaks the Vis session protocol and runs session code in a
child process using the selected Python 3.12 or newer. Vis sets up the OS jail.
Build and test on the host with Cargo. `build-package.py` stages the worker
with the Python sources and SDK in a Vis runtime package.

The child moves its control pipes off standard input and output before it runs
session code. It sends output and host calls over those pipes. The Python audit
hook reports denied operations; the OS jail remains the security boundary.
Cancellation interrupts Python code without resetting its globals. A native
call that holds the GIL can delay both cancellation and `dump_stacks`.

To test the worker with a specific interpreter:

```sh
VIS_TEST_PYTHON=/absolute/path/to/python3.12 \
  cargo test --locked -j2 --manifest-path native/session-worker/Cargo.toml
```
