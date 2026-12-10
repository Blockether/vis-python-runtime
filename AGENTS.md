# vis-python-runtime guidance

- `native/session-worker/` owns the Rust session worker. Vis owns the wire
  contract, jail, host tools and UI. Keep the worker protocol compatible.
- `resources/vis-python/` owns session Python. `package/session/` owns the
  runtime descriptor and extension peer. Keep trusted extensions out of the
  session process. Use system Python 3.12 or newer; do not bundle Python or uv.
- `sdk/` owns the Python SDK. Its lock pins the Vis contract and test inputs.
- `build-package.py` stages the worker and Python files. Use
  `VIS_PYTHON_VERSION` as the sole runtime version source.
- Run worker tests with `cargo test --locked -j2 --manifest-path
  native/session-worker/Cargo.toml`. Run pytest for SDK or package changes.
  Test with Python 3.12 and 3.14 when available.
- Keep `resources/tla/` models and `scripts/check-tla` separate from the package.
- Commit, push or release only on request. Stage by path, keep hooks on and
  use `type(scope): summary` (under 72 characters) plus `Vis-Session: <uuid>`.
- Do not restart a consumer gateway for tests.
