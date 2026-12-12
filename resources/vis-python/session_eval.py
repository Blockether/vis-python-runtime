"""Native top-level await and print-first output for one eval."""

import ast
import contextlib
import importlib
import inspect
import io
import os
import re
import sys
import threading
import traceback
import types

from session_platform import WakeupPipe


def _load_asyncio():
    if os.name == "nt":
        # CPython opens a TCP socket as soon as _overlapped is imported.
        # LPAC denies that probe. Asyncio's scheduler does not use this module.
        def unavailable(name):
            if name.startswith("__"):
                raise AttributeError(name)
            raise NotImplementedError("Overlapped I/O is unavailable in Vis sessions.")

        stub = types.ModuleType("_overlapped")
        stub.__getattr__ = unavailable
        sys.modules.setdefault(stub.__name__, stub)
    return importlib.import_module("asyncio")


asyncio = _load_asyncio()


if os.name == "nt":
    from asyncio import windows_events

    class WakeupEvent(threading.Event):
        def select(self, timeout=None):
            self.wait(timeout)
            # Callbacks already enqueued will run in this iteration. A later
            # callback sets the event again before the next select.
            self.clear()
            return ()

    class Loop(asyncio.BaseEventLoop):
        def __init__(self):
            super().__init__()
            self._selector = WakeupEvent()

        def _write_to_self(self):
            self._selector.set()

        def _process_events(self, _events):
            pass

    # Guest asyncio.run() (outside an active loop) uses the same scheduler.
    if hasattr(windows_events, "_WindowsSelectorEventLoopPolicy"):
        policy = windows_events._WindowsSelectorEventLoopPolicy
        windows_events._DefaultEventLoopPolicy = policy
        asyncio.EventLoop = Loop
    else:
        policy = windows_events.WindowsSelectorEventLoopPolicy
        asyncio.DefaultEventLoopPolicy = policy
    policy._loop_factory = Loop
else:

    class Loop(asyncio.SelectorEventLoop):
        # Use a pipe in place of the selector loop's socketpair. The jail can
        # deny creation of all sockets.
        def _make_self_pipe(self):
            rd, wr = os.pipe()
            os.set_blocking(rd, False)
            os.set_blocking(wr, False)
            self._ssock = WakeupPipe(rd, "rb")
            self._csock = WakeupPipe(wr, "wb")
            self._internal_fds += 1
            self._add_reader(rd, self._read_from_self)


class SyncInterrupt:
    # Arm CPython from the reader. A guest back edge delivers cancellation even
    # when the event loop cannot run. Native stalls still need host teardown.
    TOOL = 4

    def __init__(self, namespace):
        self.namespace = namespace
        self.owner = threading.get_ident()
        self.armed = False
        sys.monitoring.use_tool_id(self.TOOL, "vis interrupt")
        sys.monitoring.register_callback(
            self.TOOL, sys.monitoring.events.JUMP, self.jump
        )

    def arm(self):
        self.armed = True
        sys.monitoring.set_events(self.TOOL, sys.monitoring.events.JUMP)

    def disarm(self):
        self.armed = False
        sys.monitoring.set_events(self.TOOL, 0)

    def jump(self, _code, offset, target):
        if (
            self.armed
            and target <= offset
            and threading.get_ident() == self.owner
            and sys._getframe(1).f_globals is self.namespace
        ):
            self.armed = False
            raise asyncio.CancelledError


def text_prefix(text, limit):
    # Slice before encoding so large guest writes do not allocate another copy.
    raw = text[:limit].encode("utf-8", "replace")
    return raw[:limit].decode("utf-8", "ignore")


class Output:
    def __init__(self, ident, limits, send):
        self.ident = ident
        self.limits = limits
        self.send = send
        self.seq = 0
        self.bytes = 0
        self.truncated = False
        self.attached = True
        self.lock = threading.Lock()

    def detach(self):
        with self.lock:
            self.attached = False

    def write(self, stream, text):
        with self.lock:
            return self._write(stream, text)

    def _write(self, stream, text):
        if not self.attached or self.truncated:
            return len(text)
        offset = 0
        while offset < len(text):
            size = min(
                self.limits["output_event_bytes"],
                self.limits["output_bytes"] - self.bytes,
            )
            if self.seq >= self.limits["output_events"] or size <= 0:
                break
            chunk = text_prefix(text[offset : offset + size], size)
            if not chunk or not self.send(
                {
                    "event": "output",
                    "eval": self.ident,
                    "seq": self.seq + 1,
                    "stream": stream,
                    "text": chunk,
                },
                output=True,
            ):
                break
            offset += len(chunk)
            self.seq += 1
            self.bytes += len(chunk.encode())
        self.truncated = offset < len(text)
        return len(text)


class Stream(io.TextIOBase):
    encoding = "utf-8"
    errors = "replace"

    def __init__(self, output, name):
        self.output = output
        self.name = name

    def write(self, text):
        if not isinstance(text, str):
            raise TypeError("Output must be text.")
        return self.output.write(self.name, str.__str__(text))

    def writable(self):
        return True


def span(source, first, last, start, end, *, characters=False):
    if not (first and last and 1 <= first <= last and start >= 0 and end >= 0):
        return None
    # Count CRLF widths, but not Unicode separators outside Python's grammar.
    offsets = {}
    cursor = byte_offset = 0
    breaks = re.finditer(r"\r\n|\r|\n", source)
    for number in range(1, last + 1):
        newline = next(breaks, None)
        line_end = newline.start() if newline else len(source)
        raw = source[cursor:line_end]
        if number in (first, last):
            for key, line, col in (("start", first, start), ("end", last, end)):
                if line == number:
                    size = (
                        len(raw[:col].encode())
                        if characters
                        else min(col, len(raw.encode()))
                    )
                    offsets[key] = byte_offset + size
        if number == last:
            offsets["end"] = max(offsets["start"], offsets["end"])
            return offsets
        if newline is None:
            return None
        byte_offset += len(raw.encode()) + len(newline.group())
        cursor = newline.end()


def fault(error, source, filename, name, maximum, *, restored=False):
    code = getattr(error, "code", None)
    if type(code) is not str or not code or text_prefix(code, 128) != code:
        code = "syntax" if isinstance(error, SyntaxError) else "python"
    detail = error.msg if isinstance(error, SyntaxError) else str(error)
    if restored and type(error) is NameError and error.name:
        detail += (
            ". This worker restored saved data only. Check globals() and the spelling. "
            "For a previous helper, redefine it or repeat its import once."
        )
    result = {
        "code": code,
        "message": text_prefix(f"{type(error).__name__}: {detail}", maximum) or "Error",
    }
    loc = None
    if isinstance(error, SyntaxError) and error.filename == filename:
        loc = span(
            source,
            error.lineno,
            error.end_lineno,
            (error.offset or 0) - 1,
            (error.end_offset or 0) - 1,
            characters=True,
        )
    else:
        for frame in traceback.extract_tb(error.__traceback__):
            if (
                frame.filename == filename
                and frame.colno is not None
                and frame.end_colno is not None
            ):
                loc = span(
                    source, frame.lineno, frame.end_lineno, frame.colno, frame.end_colno
                )
    if loc is not None:
        result["span"] = loc
        result["frames"] = [{"name": name, "span": loc}]
    return result


async def execute(source, filename, namespace):
    code = compile(
        source,
        filename,
        "exec",
        flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
        dont_inherit=True,
    )
    value = eval(code, namespace)
    if inspect.iscoroutine(value):
        await value


@contextlib.contextmanager
def redirect(output):
    with (
        contextlib.redirect_stdout(Stream(output, "stdout")),
        contextlib.redirect_stderr(Stream(output, "stderr")),
    ):
        yield


async def drain_tasks():
    current = asyncio.current_task()
    detached = asyncio.all_tasks() - {current}
    while detached:
        for task in detached:
            task.cancel()
        await asyncio.gather(*detached, return_exceptions=True)
        detached = asyncio.all_tasks() - {current}
