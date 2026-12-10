"""Route subprocess and os.system through the Vis session shell.

Python here never starts a process itself. When the host binds the session shell,
these stand-ins run each command as a Vis shell task, so the host supervises,
logs and stops it like any other shell command. Without the binding they raise.
"""

import io
import os
import shlex
import subprocess
import sys

SHELL, WAIT, OPERATION = (
    "session.shell",
    "session.shell_wait",
    "session.shell_operation",
)
WAIT_STEP = 600
OFF = (
    "vis sandbox: shell commands are off in this session, so subprocess, "
    "os.system and os.popen cannot run"
)
_ORIGINAL = (subprocess.Popen, os.system)
_call = None


def install(call):
    """Route processes through `call(tool, args)`, or refuse them when it is None."""
    global _call
    _call = call
    subprocess.Popen = ShellPopen
    os.system = system


def _host(tool, **args):
    if _call is None:
        raise RuntimeError(OFF)
    return _call(tool, args)


def _command(args, shell):
    if isinstance(args, (str, bytes)):
        return os.fsdecode(args)
    words = [os.fsdecode(os.fspath(word)) for word in args]
    if os.name == "nt":
        return "& " + " ".join("'" + word.replace("'", "''") + "'" for word in words)
    return shlex.join(words)


def _text(data):
    if data is None:
        return None
    return data if isinstance(data, str) else bytes(data).decode("utf-8", "replace")


class _Output(io.RawIOBase):
    """The output of a command; the first read waits for the command to end."""

    def __init__(self, popen):
        self.popen = popen
        self.data = None
        self.at = 0

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.data is None:
            self.data = self.popen._finish()
        count = min(len(buffer), len(self.data) - self.at)
        buffer[:count] = self.data[self.at : self.at + count]
        self.at += count
        return count


class ShellPopen:
    """A subprocess.Popen that runs the command as a Vis shell task.

    stderr comes merged into stdout, as the shell task records one log.
    """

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
        self.args = args
        self.pid = None
        self.returncode = None
        self._handle = None
        self._output = None
        self._text = bool(text or universal_newlines or encoding or errors)
        self._sinks = (stdout, stderr)
        self._options = {"command": _command(args, shell)}
        if cwd is not None:
            self._options["cwd"] = os.fsdecode(os.fspath(cwd))
        if env is not None:
            changed = {
                os.fsdecode(k): os.fsdecode(v)
                for k, v in env.items()
                if os.environ.get(os.fsdecode(k)) != os.fsdecode(v)
            }
            if changed:
                self._options["env"] = changed
        self.stdin = io.BytesIO() if stdin == subprocess.PIPE else None
        self.stdout = self.stderr = None
        if stdout == subprocess.PIPE:
            reader = io.BufferedReader(_Output(self))
            self.stdout = (
                io.TextIOWrapper(reader, encoding or "utf-8", errors or "strict")
                if self._text
                else reader
            )
        if stderr == subprocess.PIPE:
            self.stderr = io.StringIO() if self._text else io.BytesIO()
        if hasattr(stdin, "read"):
            self._start(stdin.read())
        elif self.stdin is None:
            self._start(None)

    def _start(self, data):
        if self._handle is not None:
            return
        options = dict(self._options)
        if data:
            options["stdin"] = _text(data)
        started = _host(SHELL, options=options)
        self._handle = {"id": started["id"], "token": started["token"]}
        self._settle(started.get("snapshot") or {})

    def _settle(self, snapshot):
        if snapshot.get("status") in (None, "running", "starting"):
            return False
        code = snapshot.get("exit")
        self.returncode = code if isinstance(code, int) else -9
        out = snapshot.get("out") or ""
        if snapshot.get("out_omitted_chars") or snapshot.get("is_eof") is False:
            out = _host(
                OPERATION,
                handle=self._handle,
                operation="logs",
                options={"offset": 0, "max_pages": 1_000_000},
            )
        self._output = _text(out).encode("utf-8")
        return True

    def _wait(self, timeout):
        if self._handle is None:
            data = self.stdin.getvalue() if self.stdin is not None else None
            self._start(data)
        left = timeout
        while self.returncode is None:
            step = WAIT_STEP if left is None else max(0.0, min(left, WAIT_STEP))
            try:
                reply = _host(WAIT, handles=[self._handle], timeout=step)
            except BaseException:
                # An interrupted wait must not leave the command running.
                self.kill()
                raise
            finished = reply.get("finished") or []
            if finished and self._settle(finished[0].get("snapshot") or {}):
                break
            if left is not None:
                left -= step
                if left <= 0:
                    raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode

    def _finish(self):
        self._wait(None)
        return self._output or b""

    def _deliver(self):
        """Send the output where stdout asked, once, after the command ended."""
        sink = self._sinks[0]
        if sink == subprocess.PIPE or self._output is None:
            return
        data, self._output = self._output, b""
        if sink is None:
            sys.stdout.write(data.decode("utf-8", "replace"))
        elif hasattr(sink, "write"):
            try:
                sink.write(data)
            except TypeError:
                sink.write(data.decode("utf-8", "replace"))

    def wait(self, timeout=None):
        code = self._wait(timeout)
        self._deliver()
        return code

    def poll(self):
        if self.returncode is None and self._handle is not None:
            self._wait(0)
        return self.returncode

    def communicate(self, input=None, timeout=None):
        if self._handle is None:
            buffered = self.stdin.getvalue() if self.stdin is not None else b""
            self._start(input if input is not None else buffered)
        self.wait(timeout)
        out = self.stdout.read() if self.stdout is not None else None
        err = ("" if self._text else b"") if self.stderr is not None else None
        return out, err

    def send_signal(self, _signal):
        self.kill()

    def kill(self):
        """Stop the shell task, also while the eval is being interrupted."""
        if self._handle is not None and self.returncode is None:
            self.returncode = -9
            self._output = b""
            options = {"handle": self._handle, "operation": "cancel", "options": {}}
            _call(OPERATION, options, False)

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
