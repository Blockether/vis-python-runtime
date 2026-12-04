# Python package session block

This model covers the guest side of one `--runtime-session` connection. The
session lane runs eval, capture, and stop. The socket reader can accept a cancel
or a host reply while that lane waits for a host service.

## Code map

Java paths in this table are under `src/java/com/blockether/vispython/`.
Python paths are under `resources/vis-python/`.

| Action | Code | Rule |
|---|---|---|
| `QueueEval`, `QueueLaneOp` | `Worker.java`, `Peer.pumpSession`, `RuntimeSession.enqueueEval`, and `RuntimeSessionEval.enqueue` | The reader records each admitted block ID before it sends the eval to the single-thread executor. Capture and stop use the same executor. Cancel and host replies do not wait in this queue. |
| `Begin` | `RuntimeSessionEval.java`, `eval`; `RuntimeSessionTools.java`, `withBlock` | Remove this block ID from the queue under the lifecycle lock. If it is marked, return `cancelled` without running the source. Otherwise publish the active block and run its source. |
| `Cancel` | `Worker.java`, `Peer.pumpSession`; `RuntimeSessionEval.java`, `cancel` | The reader accepts a string call ID. Under the lifecycle lock, it marks and tries to interrupt the block only if the active ID matches. If the ID is queued instead, it marks that entry. An unknown ID has no effect. |
| `Request` | `vis_session_shell.py`, `_seconds`, `_bindings`, and `wrap`; `vis_session_services.py`, `wrap`; `vis_session.py`, `_wrapper`; `RuntimeSessionTools.java`, `call`; `Worker.java`, `Peer.requestFrame` | The shell shim checks the wait time before it passes the arguments to the session wrapper. The wrapper sends a bound tool call. Java checks that the call has the active block ID, adds a new request ID, and waits for a reply. |
| `Receive` | `Worker.java`, `Peer.pumpSession` and `Peer.completeReply` | A frame with no operation can complete a pending future only if its number finds that future in the map. A reply with an unknown ID does not change it. |
| `Resume` | `Worker.java`, `Peer.requestFrame`; `RuntimeSessionTools.java`, `call`; `vis_session.py`, `_wrapper`; `vis_session_services.py`, `wrap` | The future yields the reply and the pending entry is removed. The Python wrapper returns a value or raises the tool error. The model permits either to continue into block cleanup; the block can also catch the error. |
| `Finish` | `vis_runtime.py`, `run_block_json` and `run_block`; `async_runtime.py`, `__vis_run_async__` and `__vis_drive__`; `RuntimeSessionEval.java`, `eval` | The guest runs the compiled block and completes its cleanup. Java clears `active`, closes block output, and selects `cancelled` before it selects a guest result or error. |
| `ScopeExit` | `async_runtime.py`, `__vis_asyncio__.timeout` and `__vis_Timeout__.__aexit__` | When a local timeout scope exits normally, a set deadline at or before the current time raises `TimeoutError`. This action takes the path where the block does not catch that error. |
| `SendEvalReply` | `Worker.java`, `Peer.answerSession` | Send the eval reply before the executor runs the next request. |
| `RunLaneOp` | `Worker.java`, `Peer.pumpSession`, `Peer.answerSession`, and `RuntimeSession.answer`; `RuntimeSessionState.java`, `capture`; `vis_snapshot.py`, `capture_package` | The same executor runs capture after the preceding eval reply. Capture reads the guest globals and returns a checkpoint. Stop sends its reply before it shuts down socket input. |
| `ReadEnd`, `PumpExit` | `Worker.java`, `Peer.pumpSession`, `Peer.failPending`, `serveSession`, and `main` | On EOF or local input shutdown, fail pending host futures and shut down the executors. The process leaves. A host deadline is another cause of EOF, not a local eval timer. |

## Assumptions and bounds

- Start after a valid hello with one bound service and valid eval frames. Use
  two evals with distinct block IDs. For each eval the model permits a cancel
  before it starts, while it runs, and after it returns. The value `3` is an
  unrelated cancel ID, which can also arrive in each of these states. The model
  does not track a separate eval while the current eval is active; a busy lane
  holds the queued eval in the `queued` state for the cancel interleaving.
- At most one reverse request per block. The model uses the originating block
  number in place of each fresh request ID. It uses caller `0` for an unscoped
  call. Other admission checks in `RuntimeSessionTools.call` are assumed to
  pass. A false `shellWaitValid` represents a negative number given to the shell
  `wait` shim. Regular tool calls do not use that argument.
- A cancel can set the Java result flag without making a native call return.
  In particular, `Peer.requestFrame` has no timer on `waiting.get()`. This
  model does not promise that a cancel alone releases that wait. It does not
  model the native interrupt retries or when Python sees the exception.
- The clock is an input. `due` means a set local scope deadline has passed.
  `ScopeExit` covers a normal scope exit with no prior scope cancellation. It
  does not cover clock resolution or promise preemption of a blocking call.
  The host owns the block wall limit. Vis `runtime/process.clj` (`request!`,
  `wait-for!`, `eval-source!`, and `finish!`) waits up to the limit and closes the
  connection on timeout. The worker does not use `eval.limits.timeout_ms` to
  start a timer. The `deadline` close path assumes that the close reaches the
  reader. An external process kill need not run the reader cleanup.
- Treat a send and its successful return as one step. At reader exit, check the
  pending futures at `failPending`, before executor shutdown. The model does
  not cover transport errors, parallel guest callbacks, output quotas,
  checkpoint encoding or restore, host storage, or rollback of guest writes.
  Capture running after eval does not mean the host saved that checkpoint.

## Results

| Property | Rule | Mutant |
|---|---|---|
| `QueuedCancelPreventsStart` | A cancel for an eval that is still in the queue prevents its source from running. | `ignoreQueuedCancel`: omit the early return for a matching pending cancel. |
| `CancelTargetsActiveBlock` | A cancel for a different ID cannot mark the current block. | `ignoreCancelTarget`: omit the active ID check in cancel. |
| `RequestsUseActiveBlock` | An unscoped call does not reach the host service. | `ignoreRequestBlock`: omit the active block check in the Java tool call. |
| `ShellWaitNeedsValidTimeout` | A shell wait with a negative timeout does not reach the host. | `ignoreShellTimeoutValue`: omit the negative-number check. |
| `ReplyMatchesRequest` | A reply for a different request cannot settle this future. | `ignoreReplyId`: accept a reply without matching its ID. |
| `CancelWinsEvalResult` | An eval marked cancelled cannot return guest success or a guest error. | `ignoreCancelResult`: omit the final cancellation check. |
| `ExpiredScopeRaisesTimeout` | A normal local scope exit after its deadline cannot succeed. | `ignoreScopeDeadline`: omit the elapsed-time check on scope exit. |
| `LaneOpsFollowEvalReply` | Capture and orderly stop do not overtake an eval already in the lane. | `skipSerialLane`: run a queued lane operation without waiting for the eval. |
| `CloseFailsPending` | After the reader's cleanup, a host future is not still waiting for a reply. | None. |

## Regression with an extra cancel

The normal config permits an unrelated cancel before a queued eval starts.
`faults/SessionBlock_overwrittenCancel.cfg` restores the old fault: a cancel
for an unrelated ID replaces the mark for the queued ID. This trace must fail
`QueuedCancelPreventsStart`.

The worker test holds block A at a host call, sends eval B, cancels B and then
cancels an unused ID. Both cancel requests return empty success. After A
resumes, B returns `cancelled` without output. Vis sends only one eval at a
time and retires the worker after it cancels that eval.

Run `scripts/check-tla --only SessionBlock` from the runtime root.
