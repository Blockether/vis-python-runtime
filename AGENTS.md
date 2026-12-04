# vis-python-runtime guidance

This repo owns embedded CPython, confinement, the SDK and the host shims. Vis owns host tools and UI.

## Invariants

- `native/vispython/` is build input. JVM calls its C ABI, not raw CPython.
- `src/java/com/blockether/vispython/`: typed `invokeExact` downcalls and static host upcalls, never reflection.
- `src/clj/com/blockether/vis_python_runtime.clj` shapes arguments and keyword maps; no bridge logic (`skin-test`).
- `resources/vis-python/` owns all guest sources (`vis_runtime.py` too). Import, do not interpolate.
- Resolve `resources/vis-python-runtime/SOURCES` entries against its URL, not a directory name or `user.dir` (`sources_test.clj`).
- One interpreter, GIL, import cache and pool per process; globals per session (`threads_test.clj`).
- C owns process-wide confinement and thread limits. Host supplies session directories; runtime adds interpreter and bytecode-cache access (`confinement_test.clj`, `threads_test.clj`).
- Host calls: JSON in and out, no re-encoding (`host_test.clj`).
- Diagnostics: bounded C ring, off by default, host pull even during blocks. Only host-selected names, counts and times; no guest data, paths or exception text (`log_test.clj`).
- Load on first use (`VIS_PYTHON_NATIVE_PATH` or classpath); no build-time linking or fixed `System/loadLibrary`.
- No runtime deps in `deps.edn`; no Clojars. Consumers pin release commits with tools.deps. GitHub Releases ship the jar and native archives. Keep `libvispython` in `generated/prebuilds/`, not on PATH. Vis owns the process-jail consumer. Archives preserve symlinks and execute bits.
- Version only from `VIS_PYTHON_VERSION`; no overrides or snapshot suffixes. Generate `vis-python-runtime/VERSION`, not bare `VERSION`.

## Decide

- Choose files -> read only relevant owners; keep details in code/tests.
- In scope -> proceed locally; fix your failures and report blockers.
- TLA+ models live in `resources/tla/`; `scripts/check-tla` checks them. The jar does not ship them.
  `resources/tla/host/` binds the host models of Vis to this runtime; `host-models.lock` pins their Vis commit and digests.
- Docs-only change -> check content, links and diff; no native rebuild.
- Runtime change -> test affected code. Report JVM and native-image results separately; builds prove neither.
- Commit, push, publish or change external systems -> only on request. End-to-end consumer work covers commit, push, pin bump and release if native libs change; report them.
- Destructive action or history rewrite -> confirm first.
- Test in a consumer -> do not restart its gateway.
- Commit -> use configured human identity, `type(scope): summary` (<72 chars), `Vis-Session: <bare-uuid>`. Keep hooks on; no profanity, private deployment details or secrets in tracked text or commits.
- Trusted extension Python -> use a separate process, not an unconfined sandbox session.
- Host shims use `resources/vis-host-python/`. Change the host-call contract -> verify in Vis.
- The SDK project is `sdk/`. Its lock names the Vis commit that supplies the contract and test inputs.
- FFM alias -> set `--enable-native-access=ALL-UNNAMED`.
- New downcall -> register in `resources/META-INF/native-image/com.blockether/vis-python-runtime/`, not consumer flags (`native_reachability_test.clj`).
- Edit Clojure -> keep form comments and a blank line between top-level forms.
- Tests or lint -> keep existing setup (cognitect test-runner, `clojure.test`, not Lazytest).
- Need a skill -> none here; do not copy Vis UI skills.

## Commands

- JVM tests -> `clojure -T:build javac` before `clojure -M:test`; `target/classes` can be stale.
- Build native archive -> `clojure -T:build platform-archive :platform <tag>`.
