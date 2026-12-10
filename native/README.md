# Native session worker

`session-worker/` speaks the Vis session protocol and runs session code in a
child process using the selected Python 3.12 or newer. Vis sets up the OS jail.
Build and test on the host with Cargo. `build-package.py` stages the worker
with the Python sources and SDK in a Vis runtime package.
