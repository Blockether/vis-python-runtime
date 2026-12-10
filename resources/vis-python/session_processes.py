"""Run Python subprocesses as supervised Vis shell tasks."""

import asyncio
import io
import os
import shlex
import subprocess
import sys
import time

SHELL, WAIT, OPERATION = (
    "session.shell",
    "session.shell_wait",
    "session.shell_operation",
)
WAIT_STEP = 600
OFF = (
    "vis sandbox: shell commands are off in this session, so subprocess, "
    "os.system, os.popen and asyncio subprocesses cannot run"
)
_call = _call_async = None


def install(call, call_async=None):
    """Route process creation through the session, or refuse it with shell off."""
    global _call, _call_async
    _call, _call_async = call, call_async
    subprocess.Popen = ShellPopen  # os.popen looks up subprocess.Popen at call time.
    os.system = system
    asyncio.create_subprocess_exec = asyncio.subprocess.create_subprocess_exec = (
        create_exec
    )
    asyncio.create_subprocess_shell = asyncio.subprocess.create_subprocess_shell = (
        create_shell
    )


def _host(tool, **args):
    if _call is None:
        raise RuntimeError(OFF)
    return _call(tool, args)


async def _host_async(tool, **args):
    if _call_async is None:
        raise RuntimeError(OFF)
    return await _call_async(tool, args)


def _command(args):
    if isinstance(args, (str, bytes, os.PathLike)):
        return os.fsdecode(args)
    words = [os.fsdecode(os.fspath(word)) for word in args]
    if os.name == "nt":
        return "& " + " ".join("'" + word.replace("'", "''") + "'" for word in words)
    return shlex.join(words)


def _text(data):
    return data if isinstance(data, str) else bytes(data).decode("utf-8", "replace")


def _options(args, cwd, env, stdin):
    options = {"command": _command(args)}
    if cwd is not None:
        options["cwd"] = os.fsdecode(os.fspath(cwd))
    if env is not None:
        changed = {
            os.fsdecode(k): os.fsdecode(v)
            for k, v in env.items()
            if os.environ.get(os.fsdecode(k)) != os.fsdecode(v)
        }
        if changed:
            options["env"] = changed
    if stdin == subprocess.PIPE:
        options["is_stdin_open"] = True
    elif hasattr(stdin, "read"):
        options["stdin"] = _text(stdin.read())
    return options


def _write_sink(sink, data, inherited):
    if not data or sink in (subprocess.PIPE, subprocess.DEVNULL, subprocess.STDOUT):
        return
    if sink is None:
        inherited.write(_text(data))
    elif isinstance(sink, int):
        while data:
            data = data[os.write(sink, data) :]
    else:
        try:
            sink.write(data)
        except TypeError:
            sink.write(_text(data))


class _ShellTask:
    def __init__(self, started, stdout, stderr):
        self.handle = {"id": started["id"], "token": started["token"]}
        self.snapshot = started.get("snapshot") or {}
        self.pid = None
        self.returncode = None
        self.streams = ("out",) if stderr == subprocess.STDOUT else ("stdout", "stderr")
        self.sinks = (stdout, stderr)
        self.output = {}
        self.delivered = False
        self.update(self.snapshot)

    def update(self, snapshot):
        self.pid = snapshot.get("pid") or self.pid
        if snapshot.get("status") in (None, "running", "starting"):
            return False
        self.snapshot = snapshot
        return True

    def wait_args(self, timeout):
        return {"handles": [self.handle], "timeout": timeout}

    def waited(self, reply):
        return any(
            self.update(row.get("snapshot") or {})
            for row in reply.get("finished") or []
        )

    def operation(self, operation, **options):
        return {"handle": self.handle, "operation": operation, "options": options}

    def send(self, data, last):
        return self.operation("send", text=_text(data), is_enter=False, is_last=last)

    def logs(self, stream):
        return self.operation("logs", stream=stream, offset=0, max_pages=1_000_000)

    def needs_logs(self, stream):
        return self.snapshot.get(f"{stream}_omitted_chars") or (
            stream == "out" and self.snapshot.get("is_eof") is False
        )

    def capture(self, stream, text):
        self.output[stream] = (text or "").encode("utf-8")

    def collect(self):
        for stream, sink in zip(self.streams, self.sinks):
            if sink != subprocess.DEVNULL:
                yield stream
        code = self.snapshot.get("exit")
        self.returncode = code if isinstance(code, int) else -9

    def deliver(self):
        if self.delivered:
            return
        self.delivered = True
        for stream, sink, inherited in zip(
            self.streams, self.sinks, (sys.stdout, sys.stderr)
        ):
            _write_sink(sink, self.output.get(stream, b""), inherited)


class _Input(io.RawIOBase):
    """A writable pipe; writes go to the running shell task."""

    def __init__(self, popen):
        self.popen = popen

    def writable(self):
        return True

    def write(self, data):
        if self.closed:
            raise ValueError("write to closed file")
        data = memoryview(data).tobytes()
        if data:
            self.popen._send(data)
        return len(data)

    def close(self):
        if not self.closed:
            try:
                self.popen._send(b"", last=True)
            finally:
                super().close()


class _Output(io.RawIOBase):
    """The output of a command; the first read waits for the command to end."""

    def __init__(self, popen, stream):
        self.popen = popen
        self.stream = stream
        self.data = None
        self.at = 0

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.data is None:
            self.popen.wait()
            self.data = self.popen._task.output.get(self.stream, b"")
        count = min(len(buffer), len(self.data) - self.at)
        buffer[:count] = self.data[self.at : self.at + count]
        self.at += count
        return count


class ShellPopen:
    """A subprocess.Popen that runs the command as a Vis shell task."""

    def __init__(
        self,
        args,
        bufsize=-1,
        executable=None,
        stdin=None,
        stdout=None,
        stderr=None,
        preexec_fn=None,
        close_fds=True,
        shell=False,
        cwd=None,
        env=None,
        universal_newlines=None,
        *rest,
        text=None,
        encoding=None,
        errors=None,
        **ignored,
    ):
        if _call is None:
            raise RuntimeError(OFF)
        self.args = args
        self.text_mode = bool(text or universal_newlines or encoding or errors)
        self.encoding, self.errors = encoding or "utf-8", errors or "strict"
        self._input_closed = False
        started = _host(SHELL, options=_options(args, cwd, env, stdin))
        self._task = _ShellTask(started, stdout, stderr)
        self.stdin = self.stdout = self.stderr = None
        if stdin == subprocess.PIPE:
            self.stdin = self._wrap(_Input(self))
        if stdout == subprocess.PIPE:
            self.stdout = self._wrap(
                io.BufferedReader(_Output(self, self._task.streams[0]))
            )
        if stderr == subprocess.PIPE:
            self.stderr = self._wrap(io.BufferedReader(_Output(self, "stderr")))
        self._settle(self._task.snapshot)

    def _wrap(self, stream):
        if self.text_mode:
            return io.TextIOWrapper(
                stream, encoding=self.encoding, errors=self.errors, write_through=True
            )
        return stream

    @property
    def pid(self):
        return self._task.pid

    @property
    def returncode(self):
        return self._task.returncode

    def _settle(self, snapshot):
        if self._task.update(snapshot):
            self._collect()

    def _collect(self):
        for stream in self._task.collect():
            text = self._task.snapshot.get(stream)
            if self._task.needs_logs(stream):
                text = _host(OPERATION, **self._task.logs(stream))
            self._task.capture(stream, text)

    def _send(self, data, last=False):
        if self._input_closed or self.returncode is not None:
            if data:
                raise BrokenPipeError("shell task stdin is closed")
            return
        try:
            _host(OPERATION, **self._task.send(data, last))
        except Exception as error:
            if self.poll() is None:
                raise
            if data:
                raise BrokenPipeError("shell task stdin is closed") from error
        finally:
            if last:
                self._input_closed = True

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.returncode is None:
            left = WAIT_STEP if deadline is None else deadline - time.monotonic()
            try:
                reply = _host(
                    WAIT, **self._task.wait_args(max(0, min(left, WAIT_STEP)))
                )
            except BaseException:
                # An interrupted eval must not leave the command running.
                try:
                    self.kill()
                finally:
                    self._task.returncode = -9
                raise
            if self._task.waited(reply):
                self._collect()
                break
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(self.args, timeout)
        self._task.deliver()
        return self.returncode

    def poll(self):
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None

    def communicate(self, input=None, timeout=None):
        if self.stdin is not None and not self.stdin.closed:
            if input is not None:
                input = (
                    input.encode(self.encoding, self.errors)
                    if self.text_mode
                    else memoryview(input).tobytes()
                )
            try:
                self._send(input or b"", last=True)
            except BrokenPipeError:
                pass
            finally:
                self.stdin.close()
        self.wait(timeout)
        return tuple(
            stream.read() if stream is not None else None
            for stream in (self.stdout, self.stderr)
        )

    def send_signal(self, _signal):
        self.kill()

    def kill(self):
        """Stop the shell task, also while the eval is being interrupted."""
        if self.returncode is None:
            self._input_closed = True
            _call(OPERATION, self._task.operation("cancel"), False)

    terminate = kill

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for stream in (self.stdout, self.stderr, self.stdin):
            if stream is not None:
                stream.close()
        self.wait()

    def __repr__(self):
        return f"<ShellPopen: returncode: {self.returncode} args: {self.args!r}>"


def system(command):
    """Run a command as a Vis shell task, like os.system."""
    code = ShellPopen(os.fsdecode(command), shell=True).wait()
    return code << 8 if os.name != "nt" and code >= 0 else code


class _AsyncInput:
    """Keep writes in order while the event loop waits for host replies."""

    def __init__(self, process):
        self._process = process
        self._pending = None
        self._closed = False

    def _queue(self, data, last):
        previous = self._pending

        async def send():
            if previous is not None:
                await previous
            if self._process.returncode is not None:
                if data:
                    raise BrokenPipeError("shell task stdin is closed")
                return
            await _host_async(OPERATION, **self._process._task.send(data, last))

        self._pending = asyncio.create_task(send())

    def write(self, data):
        if self._closed:
            raise BrokenPipeError("shell task stdin is closed")
        data = memoryview(data).tobytes()
        if data:
            self._queue(data, False)

    def writelines(self, lines):
        self.write(b"".join(lines))

    def _finish(self, data=b""):
        if not self._closed:
            self._closed = True
            self._queue(data, True)

    def close(self):
        self._finish()

    write_eof = close

    def can_write_eof(self):
        return True

    def is_closing(self):
        return self._closed

    async def drain(self):
        if self._pending is not None:
            await asyncio.shield(self._pending)

    wait_closed = drain


class _AsyncProcess:
    def __init__(self, started, stdin, stdout, stderr, limit):
        self._task = _ShellTask(started, stdout, stderr)
        self.stdin = _AsyncInput(self) if stdin == subprocess.PIPE else None
        self.stdout = asyncio.StreamReader(limit) if stdout == subprocess.PIPE else None
        self.stderr = asyncio.StreamReader(limit) if stderr == subprocess.PIPE else None
        self._stopping = None
        self._completion = asyncio.create_task(self._complete())

    @property
    def returncode(self):
        return self._task.returncode

    @property
    def pid(self):
        return self._task.pid

    async def _complete(self):
        readers = ((self.stdout, self._task.streams[0]), (self.stderr, "stderr"))
        try:
            while not self._task.update(self._task.snapshot):
                reply = await _host_async(WAIT, **self._task.wait_args(WAIT_STEP))
                if self._task.waited(reply):
                    break
            for stream in self._task.collect():
                text = self._task.snapshot.get(stream)
                if self._task.needs_logs(stream):
                    text = await _host_async(OPERATION, **self._task.logs(stream))
                self._task.capture(stream, text)
            self._task.deliver()
        except BaseException as error:
            for reader, _ in readers:
                if reader is not None:
                    reader.set_exception(error)
            raise
        for reader, stream in readers:
            if reader is not None:
                reader.feed_data(self._task.output.get(stream, b""))
                reader.feed_eof()
        return self.returncode

    async def wait(self):
        if self._stopping is not None:
            await asyncio.shield(self._stopping)
        return await asyncio.shield(self._completion)

    async def communicate(self, input=None):
        if self.stdin is not None:
            self.stdin._finish(
                memoryview(input).tobytes() if input is not None else b""
            )
            try:
                await self.stdin.wait_closed()
            except (BrokenPipeError, ConnectionResetError):
                pass
        await self.wait()
        out = await self.stdout.read() if self.stdout is not None else None
        err = await self.stderr.read() if self.stderr is not None else None
        return out, err

    def kill(self):
        if self.returncode is None and self._stopping is None:
            self._stopping = asyncio.create_task(
                _host_async(OPERATION, **self._task.operation("cancel"))
            )

    terminate = kill

    def send_signal(self, _signal):
        self.kill()


async def _create_async(args, stdin, stdout, stderr, limit, *, cwd=None, env=None, **_):
    if _call_async is None:
        raise RuntimeError(OFF)
    if limit <= 0:
        raise ValueError("Limit cannot be <= 0")
    started = await _host_async(SHELL, options=_options(args, cwd, env, stdin))
    return _AsyncProcess(started, stdin, stdout, stderr, limit)


async def create_exec(
    program, *args, stdin=None, stdout=None, stderr=None, limit=2**16, **kwargs
):
    return await _create_async((program, *args), stdin, stdout, stderr, limit, **kwargs)


async def create_shell(
    cmd, stdin=None, stdout=None, stderr=None, limit=2**16, **kwargs
):
    return await _create_async(cmd, stdin, stdout, stderr, limit, **kwargs)
