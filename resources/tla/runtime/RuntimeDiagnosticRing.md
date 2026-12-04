# Runtime diagnostic ring

## Code map

| Action | Code | Rule |
|---|---|---|
| `Init` | `native/vispython/vispython.c:194-212` | The ring starts empty and recording starts off. |
| `SetLogging` | `native/vispython/vispython.c:2531-2549` | The host selects the level. |
| `Record` | `native/vispython/vispython.c:234-267` | The level check can discard the event. A full ring replaces its oldest record and counts the loss. |
| `Drain` | `native/vispython/vispython.c:2585-2615` | Drain reports the loss first if there is room. It copies whole records in order and leaves the rest in the ring. |
| `Drain` | `src/java/com/blockether/vispython/Interpreter.java:508-526, 535-551` | A host can drain on a separate thread. Drain takes the ring mutex, not the GIL. |

## Assumptions and bounds

The model uses two ring slots instead of 1024, at most four records, and drain
buffers from one to six size units, including space for a final NUL byte.
Records take one or two units, including their newline. The drop report takes
two units, but C requires capacity above the line limit before it writes the
report. The model uses a line limit of three units instead of 256 bytes. For
example, a three-unit buffer can hold a short record but cannot report drops.
An event is represented by its sequence number. The level is either on for the
modeled event or off. Each record and drain is one action. The model omits races
with changes to the level, byte encoding, record content, and thread scheduling.
It does not check whether a record contains guest data or how long a drain takes.

## Results

`RuntimeDiagnosticRing.cfg` passes exhaustively in 70 states.

| Property | Rule | Mutant |
|---|---|---|
| `OffRecordsNothing` | A record attempt while off does not add a record. | `ignoreLevel` removes the level check. |
| `RingIsBounded` | The count cannot exceed the slot limit. | `ignoreFull` removes the full-ring case and always appends. |
| `OnlyWholeRecordsThatFit` | The report and the records that a drain takes fit the buffer. | `ignoreRoom` removes the room check for records. |
| `DropReportRequiresRoom` | A drain reports drops only when capacity exceeds the line limit. | `ignoreReportThreshold` removes the line limit check. |
| `OldestFirst` | A drain returns records in the order that C recorded them, without duplicates. | No separate mutant. |

The runtime tests for logging policy, guest text, overwrite, and drain during a
block are in `test/com/blockether/vis_python_runtime/log_test.clj:32-86`.
