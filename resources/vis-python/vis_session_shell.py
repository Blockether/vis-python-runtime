"""Local shell handles. The host owns the processes, waits and log cursors."""

from base64 import b64encode
from math import isfinite
from os import fspath, name as os_name
from weakref import WeakValueDictionary


def _seconds(value, *, required=False):
    if value is None and not required:
        return 0
    if value is None:
        raise TypeError("wait needs a timeout for a shell handle: wait(sh, timeout=seconds)")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value < 0:
        raise ValueError("Give a finite, nonnegative number of seconds.")
    return value


# The block deadline and Stop can end this wait sooner.
_FOREGROUND_WAIT = 30
_BACKGROUND_NOTE = 'Moved to the background. See session["shells"].'


def _bindings(namespace):
    handles = WeakValueDictionary()

    class ShellTask(namespace["ShellTask"]):
        def __init__(self, row):
            super().__init__(row)
            self._apply(row)

        def _ref(self):
            return {"id": self._id, "token": self._generation}

        def _apply(self, row):
            self._set_snapshot({"__vis_display__": row["display"], "value": row["snapshot"]})

        def _shell_call(self, operation, options):
            door = namespace["_session_shell_operation"]
            return door._vis_sync(self._ref(), operation, options)

        def _shell_op(self, name, args):
            if name == "_shell_logs":
                return namespace["__vis_as_result__"](self._shell_call("logs", {k: v for k, v in args.items() if k != "id"}))
            if name == "_shell_type":
                self._shell_call("send", args)
                return None
            raise ValueError("Unknown shell handle operation.")

        def snapshot(self):
            row = self._shell_call("snapshot", {})
            return self._snapshot_result({"__vis_display__": row["display"], "value": row["snapshot"]}, preserve_running=True)

        def cancel(self, msg=None):
            """Stop this process. Return false if it already stopped."""
            return self._shell_call("cancel", {})

        def done(self):
            return self.snapshot().status != "running"

        def cancelled(self):
            return self.snapshot().status == "stopped"

        def result(self):
            row = self._shell_call("snapshot", {})
            if row["snapshot"]["status"] == "running":
                raise namespace["InvalidStateError"]("Result is not ready.")
            self._apply(row)
            return self._snapshot

    def observe(shells, timeout):
        reply = namespace["_session_shell_wait"]([sh._ref() for sh in shells], timeout)
        return reply.map(lambda value: observed(shells, value))

    def observed(shells, reply):
        for index, info in zip(reply["done"], reply["finished"], strict=True):
            if info["snapshot"] is not None:
                shells[index]._apply(info)
        return ({shells[i] for i in reply["done"]}, {shells[i] for i in reply["pending"]})

    def final(sh):
        # A wait can see the exit without the last snapshot. Then read it once.
        return sh.snapshot() if sh._snapshot.get("status") == "running" else sh._snapshot

    def shell_handle(row):
        key = (row["id"], row["token"])
        sh = handles.get(key)
        if sh is None:
            sh = handles[key] = ShellTask(row)
        else:
            sh._apply(row)
        return sh

    def moved(sh, row):
        snapshot = row["snapshot"]
        note = " ".join(filter(None, (snapshot.get("note"), _BACKGROUND_NOTE)))
        sh._apply({"display": row["display"] + "\n" + _BACKGROUND_NOTE,
                   "snapshot": {**snapshot, "note": note}})
        return sh

    class ShellRequest:
        def __init__(self, request, timeout, foreground):
            self.request = request
            self.timeout = timeout
            self.foreground = foreground

        def __await__(self):
            return self.finish().__await__()

        def close(self):
            self.request.cancel()

        async def finish(self):
            row = await self.request
            if not isinstance(row, dict) or "token" not in row:
                return namespace["__vis_as_result__"](row)
            sh = shell_handle(row)
            if self.foreground:
                budget = _FOREGROUND_WAIT if self.timeout is None else min(self.timeout, _FOREGROUND_WAIT)
                if (await observe((sh,), budget))[0]:
                    return final(sh)
                return moved(sh, row)
            if self.timeout and not (await observe((sh,), self.timeout))[0]:
                sh._set_snapshot(sh.snapshot())
            return sh

    def bind_bash(invoke):
        def bash(command=None, opts=None, *, id=None, cwd=None, op=None, env=None, stdin=None,
                 is_tty=None, args=None, wait=None, timeout=None, background=False, **kwargs):
            """Run a confined shell command. Wait up to 30 seconds for its result.

            stdin=text or bytes feeds the command, then stdin ends. is_tty=True runs it on
            a real terminal, and sh.type(text) writes to it. args=[...] adds words after
            the command, as "$@", without quoting them again.

            background=True returns a running handle at once: use await wait(sh, timeout=seconds),
            then read sh.exit and sh.out. wait=seconds can shorten a foreground wait.
            If the limit ends first, the call returns a running handle in session["shells"].
            op='attach' with
            an id returns the handle of a live process."""
            if isinstance(command, dict) and opts is None:
                command, opts = None, command
            if opts is not None and not isinstance(opts, dict):
                raise TypeError("bash takes one command and keyword options.")
            options = {**(opts or {}), **kwargs}
            if command is not None and "command" in options:
                raise TypeError("bash command is named twice.")
            if cwd is not None:
                cwd = fspath(cwd)
            if isinstance(stdin, (bytes, bytearray, memoryview)):
                # JSON carries text only, so the bytes go as base64.
                stdin = {"base64": b64encode(bytes(stdin)).decode("ascii")}
            if isinstance(args, tuple):
                args = list(args)
            named = dict(command=command, id=id, cwd=cwd, op=op, env=env, stdin=stdin,
                         is_tty=is_tty, args=args, timeout=timeout)
            options.update((key, val) for key, val in named.items() if val is not None)
            background = options.pop("background", background)
            if not isinstance(background, bool):
                raise TypeError("bash `background` must be a bool.")
            seconds = options.pop("wait", wait)
            foreground = not background and "op" not in options
            seconds = None if foreground and seconds is None else _seconds(seconds)
            return ShellRequest(invoke(options), seconds, foreground)
        # The model verb is `powershell` on native Windows. The service stays `session.shell`.
        bash.__name__ = "powershell" if os_name == "nt" else "bash"
        return bash

    def wait(shells, timeout=None):
        """Wait for the first shell to exit. Return (done, pending) sets."""
        shells = tuple(shells) if isinstance(shells, (list, tuple, set, frozenset)) else (shells,)
        from vis_session_views import wait_tasks

        if (task_wait := wait_tasks(shells, timeout)) is not None:
            return task_wait
        # A foreground bash call gives a finished result. A wait on it ends at once.
        result = namespace["__VisShell__"]
        finished = [sh for sh in shells if isinstance(sh, result) and sh.done()]
        if finished:
            pending = {sh for sh in shells if not any(sh is f for f in finished)}
            return namespace["__vis_Already__"]((set(finished), pending))
        if not shells or not all(isinstance(sh, ShellTask) for sh in shells):
            raise TypeError("wait takes a shell handle or a nonempty collection of shell handles.")
        return observe(shells, _seconds(timeout, required=True))

    return bind_bash, wait


def wrap(namespace, service, reply):
    """Adapt a bound shell service without giving it any new authority."""
    if service not in ("shell", "shell_operation", "shell_wait"):
        return None
    if "__vis_package_shell__" not in namespace:
        namespace["__vis_package_shell__"] = _bindings(namespace)
    bind_bash, wait = namespace["__vis_package_shell__"]
    if service == "shell":
        return bind_bash(reply)
    if service == "shell_wait":
        namespace["_session_shell_wait"] = reply
        return wait
    reply.__name__ = "_session_shell_operation"
    return reply
