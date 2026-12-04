# Runtime library activation

## Code map

| Action | Code | Rule |
|---|---|---|
| `Configure` | `src/java/com/blockether/vispython/Native.java:41-50, 126-146, 174-190` | `use` changes the path for the next resolution. It does not replace an active library. |
| `Resolve` | `src/java/com/blockether/vispython/Interpreter.java:138-163` | Only the first successful resolution publishes the complete handle table. Later calls return the same table. |
| `Start` | `src/java/com/blockether/vispython/Interpreter.java:103-107, 166-179, 267-274` and `native/vispython/vispython.c:2844-2852, 2936-2945` | One JVM thread starts CPython. C returns early once startup succeeds. |
| `Run` | `native/vispython/vispython.c:3283-3296, 3303-3316, 3323-3334, 3340-3355` | The execution entry points refuse work before startup. |

## Assumptions and bounds

The model has one JVM class loader, two valid library paths, and at most two
start requests. It combines each successful resolution and startup into one
action. It omits failed loads, failed startup, direct concurrent C startup calls,
and guest bytecode. `initCount` counts visits to the native startup body after the
entry check. It does not count CPython interpreter objects.

## Results

`RuntimeLibraryActivation.cfg` passes exhaustively in 14 states.

| Property | Rule | Mutant |
|---|---|---|
| `LibraryDoesNotSwitch` | Path configuration does not replace a published handle table. | `ignoreHandleCache` removes the handle table check. |
| `InitializeOnce` | A second start request does not enter the startup body. | `ignoreStartedOnInit` removes the started check at initialization. |
| `RunOnlyWhenStarted` | No execution enters a native operation before startup. | `ignoreStartedOnRun` removes the started check at execution. |

The runtime test for library path precedence is
`test/com/blockether/vis_python_runtime/native_test.clj:19`.
