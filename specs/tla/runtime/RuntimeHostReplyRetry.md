# Runtime host reply retry

## Code map

| Action | Code | Rule |
|---|---|---|
| `Begin` | `resources/vis-python/vis_runtime.py:785-795` and `native/vispython/vispython.c:1446-1481` | The guest sends JSON as text. C passes the tool name and payload to Java with the current session and invocation. |
| `Upcall` | `src/java/com/blockether/vispython/Interpreter.java:108-115, 694-725` | Java uses a per-thread reply cache. It compares the session, invocation, tool, and payload. It saves text that does not fit and clears the cache after a fitting reply. |
| `Interrupt`, `Abort` | `native/vispython/vispython.c:1431-1442, 1480-1493, 1495-1501` | C checks for an interrupt after either upcall. If C gets an interrupt or cannot allocate a larger buffer, it returns without clearing the Java cache. |
| `ContinueFirst` | `native/vispython/vispython.c:1483-1496` | C checks for an interrupt before it uses the first reply or retries with a larger buffer. |
| `ContinueRetry`, `Finish` | `native/vispython/vispython.c:1498-1516` | C checks again for an interrupt before it uses the retry reply. |

## Assumptions and bounds

The model has one native thread and two callbacks for one `SessionId`. Both use
the same tool name and JSON payload. `InvocationId` is the C call ID for the block.
`CallbackId` is the identity of one logical callback in the model. The same
`CallbackId` applies to both upcalls in a buffer retry. Java does not receive
that identity. The model uses a small or large reply and omits host exceptions,
JSON parsing, socket transport, and nested upcalls.

The small config uses different invocation IDs. The adversarial config lets both
callbacks use one invocation ID. Neither config changes the implementation.

## Results

`RuntimeHostReplyRetry.cfg` passes exhaustively in 28 states.
`RuntimeHostReplyRetry.adversarial.cfg` fails `NoStaleReply` in 35 states.

| Property | Rule | Mutant |
|---|---|---|
| `NoStaleReply` | A delivered reply comes from the current callback. | `ignoreInvocationId` removes the invocation ID check. |
| `InvokeOnce` | A buffer retry does not execute the host function again. | `ignorePendingReply` removes use of the cached reply. |
| `InterruptBeforeDelivery` | An upcall with a pending interrupt does not deliver a reply. | `ignoreFirstInterrupt` removes the first check. `ignoreRetryInterrupt` removes the retry check. |

### Baseline defect

1. Java saves a large reply for the first callback.
2. C abandons the callback before the retry. The saved reply stays in the Java cache.
3. The next callback has the same cache key on the same thread. Java serves the
   saved reply instead of calling the host function.
4. C retries to get the whole reply. The guest receives the first callback's
   reply for the second callback.

The cache can survive an allocation failure at
`native/vispython/vispython.c:1487-1493` or an interrupt at lines 1480-1485.
The cache match at `src/java/com/blockether/vispython/Interpreter.java:701-717`
cannot distinguish the two callbacks. The existing size-retry test is
`test/com/blockether/vis_python_runtime/host_test.clj:81-94`.

**PROPOSAL:** Give each buffer retry the identity of its original callback and
require that identity for a cache hit. Release the reply when C abandons the
callback. This model does not check that proposal.
