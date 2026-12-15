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
They do not include Python. Windows packages provide extensions, not sessions.

Build a local package with Python on `PATH`:

```sh
mkdir -p target
python build-package.py macos-arm64 target/session-package
```

Use your build platform in place of `macos-arm64`. On Unix the session peer
runs directly in the interpreter that Vis selects.

## Session context and shell tasks

The gateway validates the context before configure. Python binds the full
snapshot as `ctx`. Each `ctx["access"]["filesystem"][id]` grants `read-only`
or `read-write` access to `ctx["filesystem"][id]["path"]`. Listing a root or
setting the working directory grants no access. Each configure replaces the
previous grants. Malformed capabilities leave the previous context and
permissions intact.

When the shell is enabled, `await bash.list()` returns task IDs. Use the
bound shell name for your platform. All four options are keyword-only.

```python
running = await bash.list(status="running")
finished = await bash.list(summary=True, status="finished", limit=10, offset=10)
```

With `summary=True`, each dictionary contains `id`, `status`, `started_at` and
`exit`. The host validates the options, filters by `status` (`"running"` or
`"finished"`), skips `offset` matches (a nonnegative integer), then returns at
most `limit` results (a positive integer). The example skips the first ten
finished tasks and returns summaries for the next ten.

See the [Python SDK](sdk/README.md) to write extensions or use the Vis API.
Run `scripts/check-tla` to check the [TLA+ models](resources/tla/).

[MIT license](LICENSE).
