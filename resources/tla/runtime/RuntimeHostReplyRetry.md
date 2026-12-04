# Runtime host reply retry

## Code map

| Action | Code | Rule |
|---|---|---|
| `Begin` | `resources/vis-python/vis_runtime.py:785-795` and `native/vispython/vispython.c:1453-1494` | The guest sends JSON as text. C passes the tool name and payload to Java with the current session and invocation. |
| `Upcall` | `src/java/com/blockether/vispython/Interpreter.java:108-115, 694-729` | Java uses a per-thread reply cache. It compares the session, invocation, tool, and payload. It saves text that does not fit and clears the cache after a fitting reply. |
| `Interrupt`, `Abort` | `native/vispython/vispython.c:1438-1449, 1495-1515, 1527-1535`; `src/java/com/blockether/vispython/Interpreter.java:694-699` | C checks for an interrupt after either upcall. If C abandons an oversized reply, it notifies Java to clear the cache before it returns. |
| `ContinueFirst` | `native/vispython/vispython.c:1493-1508` | C checks for an interrupt before it uses the first reply or retries with a larger buffer. |
| `ContinueRetry`, `Finish` | `native/vispython/vispython.c:1509-1525` | C checks again for an interrupt before it uses the retry reply. |

## Assumptions and bounds

The model has one native thread and two callbacks for one `SessionId`. Both use
the same tool name and JSON payload. `InvocationId` is the C call ID for the block.
`CallbackId` is the identity of one logical callback in the model. The same
`CallbackId` applies to both upcalls in a buffer retry. Java does not receive
that identity. The model uses a small or large reply and omits host exceptions,
JSON parsing, socket transport, and nested upcalls. It models the binding with
discard support, not the legacy C ABI entry point.

The small config uses different invocation IDs. The adversarial config lets both
callbacks use one invocation ID. Both pass exhaustively in 27 states.

## Results

| Property | Rule | Mutant |
|---|---|---|
| `NoStaleReply` | A delivered reply comes from the current callback. | `ignoreAbortCleanup` keeps the reply on abort. With a shared invocation, the next callback can use that reply. |
| `InvokeOnce` | A buffer retry does not execute the host function again. | `ignorePendingReply` removes use of the cached reply. |
| `InterruptBeforeDelivery` | An upcall with a pending interrupt does not deliver a reply. | `ignoreFirstInterrupt` removes the first check. `ignoreRetryInterrupt` removes the retry check. |

`interrupted-oversized-host-reply-is-not-reused-test` in
`test/com/blockether/vis_python_runtime/host_test.clj` interrupts a guest while its
host call waits, then releases an oversized reply. The guest catches the
interrupt and repeats the call in the same block. It must get a new reply.

Run `scripts/check-tla --only RuntimeHostReplyRetry` from the runtime root.
