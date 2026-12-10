"""Private pipe peer for the session worker."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait
import ctypes
import json
import os
import queue
import sys
import threading
from types import ModuleType

from vis_child_policy import Policy, THREAD_CAP

_FRAME_LIMIT = 64 << 20
_SESSION = "runtime-session"
_PAR_WORKERS = 8
_EXIT = os._exit
# Bind these before the hook starts refusing native symbol lookups. A PyDLL
# keeps the caller's thread state attached, including on free-threaded builds.
_raise_async = ctypes.pythonapi.PyThreadState_SetAsyncExc
_raise_async.argtypes = [ctypes.c_ulong, ctypes.py_object]
_raise_async.restype = ctypes.c_int


class Eval:
    def __init__(self, block):
        self.block = block
        self.cancelled = False
        self.running = False
        self.loop = None


class Session:
    def __init__(self, reader, writer, confine):
        self.reader = reader
        self.writer = writer
        self.confine = confine
        self.incoming = queue.SimpleQueue()
        self.outgoing = queue.SimpleQueue()
        self.pending = {}
        self.rpc_waiters = {}
        self.lock = threading.Lock()
        self.seq = 0
        self.local = threading.local()
        self.lane = threading.get_ident()
        self.active = None
        self.namespace = None
        self.pool = ThreadPoolExecutor(
            max_workers=_PAR_WORKERS, thread_name_prefix="vis-par"
        )

    def read(self):
        try:
            while line := self.reader.readline(_FRAME_LIMIT):
                if not line.endswith(b"\n"):
                    raise ValueError("Incomplete or oversized worker frame.")
                message = json.loads(line)
                op = message["op"]
                if op == "host_reply":
                    # Waiters own their queues after registration. Late replies
                    # to an interrupted waiter have nowhere to go.
                    with self.lock:
                        waiter = self.pending.get(message["id"])
                    if waiter is not None:
                        waiter.put(message)
                elif op == "rpc_ready":
                    self.wake_rpc(message["id"])
                elif op == "cancel":
                    self.cancel(message["block"])
                elif op == "stacks":
                    self.answer(message, value=stack_sample())
                else:
                    if op == "eval":
                        with self.lock:
                            self.active = Eval(message["block"])
                    self.incoming.put(message)
        except Exception as exc:
            print(f"Python control reader: {exc}", file=sys.__stderr__)
            _EXIT(1)
        _EXIT(0)

    def write(self):
        try:
            while True:
                frame = self.outgoing.get()
                self.writer.write(
                    json.dumps(frame, ensure_ascii=True).encode("ascii") + b"\n"
                )
                self.writer.flush()
        except Exception as exc:
            print(f"Python control writer: {exc}", file=sys.__stderr__)
            _EXIT(1)

    def answer(self, request, **answer):
        self.outgoing.put({"id": request["id"], **answer})

    def cancel(self, block):
        with self.lock:
            active = self.active
            if active is None or active.block != block or active.cancelled:
                return
            active.cancelled = True
            if active.running:
                self.interrupt(self.lane, asyncio.CancelledError)
                loop = active.loop
            else:
                loop = None
        if loop is not None:
            try:
                loop.call_soon_threadsafe(lambda: None)
            except (RuntimeError, OSError):
                pass  # The guest closed the loop at the same time.

    def interrupt(self, ident, exc):
        self.policy.local.interrupt = True
        try:
            _raise_async(ident, exc)
        finally:
            self.policy.local.interrupt = False

    def set_loop(self, loop):
        if threading.get_ident() == self.lane:
            with self.lock:
                if self.active is not None:
                    self.active.loop = loop

    async def wait_rpc(self, ident, done):
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        try:
            with self.lock:
                self.rpc_waiters.setdefault(ident, {})[ready] = loop
            # Register first: a reply can arrive before or during this check.
            if not done():
                await ready
        finally:
            with self.lock:
                waiters = self.rpc_waiters.get(ident)
                if waiters is not None:
                    waiters.pop(ready, None)
                    if not waiters:
                        self.rpc_waiters.pop(ident)

    def wake_rpc(self, ident):
        with self.lock:
            waiters = self.rpc_waiters.pop(ident, {})
        for ready, loop in waiters.items():
            try:
                loop.call_soon_threadsafe(_wake, ready)
            except (RuntimeError, OSError):
                pass  # The cancelled eval closed its loop.

    def host_call(self, tool, payload):
        waiter = queue.SimpleQueue()
        with self.lock:
            self.seq += 1
            ident = self.seq
            self.pending[ident] = waiter
        try:
            self.outgoing.put(
                {
                    "kind": "host",
                    "id": ident,
                    "session": _SESSION,
                    "block": getattr(self.local, "block", ""),
                    "tool": tool,
                    "payload": payload,
                }
            )
            while True:
                # Unlike an endless pipe read, this wait can take an async exception.
                try:
                    reply = waiter.get(timeout=0.05)
                    break
                except queue.Empty:
                    pass
            if "error" in reply:
                raise RuntimeError(reply["error"])
            return reply["value"]
        finally:
            with self.lock:
                self.pending.pop(ident, None)

    def par(self, thunks):
        block = getattr(self.local, "block", "")
        if getattr(self.local, "in_pool", False):
            return [thunk() for thunk in thunks]
        running = set()
        stopped = threading.Event()
        lock = threading.Lock()

        def run(thunk):
            self.local.block = block
            self.local.in_pool = True
            ident = threading.get_ident()
            try:
                with lock:
                    if stopped.is_set():
                        return None
                    running.add(ident)
                return thunk()
            finally:
                with lock:
                    running.discard(ident)
                self.local.block = ""
                self.local.in_pool = False

        jobs = []
        try:
            for thunk in thunks:
                jobs.append(self.pool.submit(run, thunk))
            # Poll so an interrupt can reach the thread waiting for the pool.
            pending = jobs
            while pending:
                _, pending = wait(pending, timeout=0.05)
        except BaseException as exc:
            with lock:
                stopped.set()
                for ident in running:
                    self.interrupt(ident, type(exc))
            wait(jobs)
            raise
        return [job.result() for job in jobs]

    def initialize(self, message):
        import tls_policy

        if sys.version_info < (3, 12):
            raise RuntimeError("The session needs Python 3.12 or newer.")
        limits = message["limits"] or {}
        policy = Policy(
            message["root"], message["scratch"], limits.get("filesystem", {})
        )
        tls_policy.configure(limits.get("settings", {}).get("tls_strict") is not False)
        host = ModuleType("_vis_host")
        host.call = self.host_call
        host.par = self.par
        host.set_loop = self.set_loop
        host.wait_rpc = self.wait_rpc
        host.wake_rpc = self.wake_rpc
        host.allow_processes = lambda on: setattr(policy, "processes", on is True)
        host.current_block = lambda: getattr(self.local, "block", None) or None
        host.threads = lambda: {
            "cap": THREAD_CAP,
            "live": threading.active_count() + policy.raw_threads,
        }
        if os.name == "nt":
            host.wakeup_pipe = windows_pipe(policy)
        sys.modules[host.__name__] = host
        self.confine(policy)
        policy.install_thread_cap()
        policy.install_scan_budget()
        self.policy = policy

        import vis_runtime
        import vis_session_sdk

        self.runtime = vis_runtime
        module = ModuleType(_SESSION)
        sys.modules[_SESSION] = module
        self.namespace = vars(module)
        self.namespace["VIS_PYTHON_RUNTIME_VERSION"] = message["version"]
        vis_runtime.install(self.namespace, _SESSION)
        vis_runtime._PACKAGE_OUTPUT = True
        vis_session_sdk.install(self.namespace, os.path.join(message["root"], "sdk"))

    def eval(self, message):
        active = self.active
        self.local.block = message["block"]
        self.policy.scan_boundary(True)
        try:
            try:
                with self.lock:
                    if active.cancelled:
                        return {}
                    active.running = True
                return json.loads(
                    self.runtime.run_block_json(message["source"], self.namespace)
                )
            finally:
                with self.lock:
                    active.running = False
                    self.active = None
        except asyncio.CancelledError:
            return {}
        finally:
            self.local.block = ""
            self.policy.scan_boundary(False)

    def run(self):
        threading.Thread(target=self.read, name="vis-pipe-reader", daemon=True).start()
        threading.Thread(target=self.write, name="vis-pipe-writer", daemon=True).start()
        while True:
            message = self.incoming.get()
            op = message["op"]
            try:
                result = None
                if op == "initialize":
                    self.initialize(message)
                elif op == "eval":
                    result = self.eval(message)
                elif op == "value":
                    result = json.loads(
                        self.runtime.run_json(message["source"], self.namespace)
                    )
                elif op == "exec":
                    exec(message["source"], self.namespace)
                else:
                    raise ValueError("Unknown worker operation.")
                self.answer(message, value=result)
            except BaseException as exc:
                self.answer(message, error=f"{type(exc).__name__}: {exc}")


def _wake(ready):
    if not ready.done():
        ready.set_result(None)


def stack_sample():
    lines = []
    size = 0
    for ident, frame in sys._current_frames().items():
        lines.append(f"Thread 0x{ident:x} (most recent call first):\n")
        while frame is not None:
            code = frame.f_code
            line = f"  File {code.co_filename!r}, line {frame.f_lineno} in {code.co_name}\n"
            size += len(line.encode("utf-8", "replace"))
            if size > 60 * 1024:
                break
            lines.append(line)
            frame = frame.f_back
        if size > 60 * 1024:
            break
    return {"status": "written", "sample": "".join(lines)}


def windows_pipe(policy):
    import _winapi
    from asyncio.windows_utils import pipe
    import msvcrt

    def wakeup_pipe():
        # Only the IOCP loop's local wakeup pipe needs a Windows handle.
        policy.local.pipe = True
        try:
            reader, writer = pipe(duplex=False, overlapped=(True, False))
            try:
                return reader, msvcrt.open_osfhandle(writer, os.O_WRONLY | os.O_BINARY)
            except BaseException:
                _winapi.CloseHandle(reader)
                _winapi.CloseHandle(writer)
                raise
        finally:
            policy.local.pipe = False

    return wakeup_pipe
