# vis-python-runtime guidance

This repo owns the Python language part of Vis: guest sources, host shims, the
package build, the SDK and the guest TLA+ models. Vis owns process supervision,
the jail, host tools and UI.

## Invariants

- The runtime is the language only: run a block, keep the session variables,
  show values, bind tools as awaitable functions, interrupt without losing the
  variables. Supervision, tasks, shells, checkpoint policy, validation and views
  belong in the Vis gateway, once for all runtimes. Do not add them here.
- System Python 3.12 or newer. Never bundle Python, a JVM or a second language.
- `native/session-worker/` (Rust) is temporary. Add no features to it; it goes
  when Vis supervises Python itself.
- No version names (v1, v2) in files, flags, docs or commits. One interface; a
  cutover replaces the old one in the same work.
- `resources/vis-python/` owns all guest sources. Import them; do not interpolate.
- `resources/vis-host-python/` owns the host shims. Change the host-call
  contract -> verify in Vis.
- Every bound tool is async: host work through awaitable RPCs, extension
  handlers async (refused at bind otherwise).
- Host calls: JSON in and out, no re-encoding.
- Version only from `VIS_PYTHON_VERSION`; no overrides or snapshot suffixes.
- `package/session/vis-runtime.json` is the only package descriptor Vis reads.
- The SDK project is `sdk/`. `sdk/vis.lock` names the Vis commit that supplies
  the contract and test inputs.
- TLA+ models live in `resources/tla/`; `scripts/check-tla` checks them.
  `resources/tla/host/` binds the host models of Vis to this runtime.

## Decide

- In scope -> proceed locally; fix your failures and report blockers.
- Docs-only change -> check content, links and diff; no package build.
- Runtime change -> build a package and run the affected tests.
- Test in a consumer -> do not restart its gateway.
- Commit -> configured human identity, `type(scope): summary` (<72 chars),
  `Vis-Session: <bare-uuid>`. Keep hooks on. No profanity, private deployment
  details or secrets in tracked text.

## Commands

- Build a package: `python build-package.py <platform> target/session-package`.
- Worker tests: `cargo test --locked -j2 --manifest-path native/session-worker/Cargo.toml`.
- SDK and package tests: the steps of `.github/workflows/ci.yml`, in a venv
  with `./sdk` and pytest installed.
- Format and lint: `ruff`.
