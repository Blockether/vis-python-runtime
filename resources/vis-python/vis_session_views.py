"""Package SDK views use the session app, media and Task services."""

import base64
from math import ceil, isfinite
from os import fspath
from weakref import ref


_PATCH = {"add", "drop", "flush", "log", "set_agent_note", "set_shortcuts", "update"}
_STATE = {"state", "values", "submission", "submissions"}


def media_fields(sdk, rule, source, kind=None, media_type=None, *, type_only=False):
    from blockether.vis._ui_runtime import _source_rule

    if isinstance(source, (bytes, bytearray, memoryview)):
        max_bytes = (
            _source_rule(rule)["probe_bytes"] if type_only
            else 786432  # The worker protocol bounds the base64 field to 1 MiB.
        )
        if type_only:
            source = source[:max_bytes]
        if len(source) > max_bytes:
            raise ValueError("The media source exceeds the session frame limit. Give a confined path.")
        request = {"base64": base64.b64encode(source).decode("ascii")}
    elif isinstance(source, str) and rule == "media" and source.startswith(("http://", "https://")):
        request = {"url": source}
    elif not type_only:
        request = {"path": fspath(source)}
    else:
        raise TypeError(_source_rule(rule)["input_type"])
    request.update({k: v for k, v in {"kind": kind, "media_type": media_type}.items() if v is not None})
    if type_only:
        request["type_only"] = True
    return sdk._invoke("view_media", rule, request)["fields"]


def call(sdk, operation, args):
    from blockether.vis import errors
    from blockether.vis._wire import to_wire

    family, _, op = operation.partition(".")
    if family != "View" or op not in _PATCH | _STATE | {"events", "close"}:
        raise errors.NotSupported("This session does not provide " + operation + ".")
    view_id = args["self"]["id"]

    def app(verb, options=None):
        return sdk._invoke("app_operation", view_id, verb, options=options or {})

    if op in _STATE:
        source = {"app": {"op": "state", "view_id": view_id}}
        return sdk._invoke("attach", source)["value"]
    if op in _PATCH:
        if args.get("validators"):
            raise errors.NotSupported("An attached view in this session does not take validators.")
        options = {"nodes": args["nodes"]} if op == "update" else {"patch": {"ops": args["ops"]}}
        return app("patch", to_wire(options))
    if op == "events":
        return app("events", {"after": args["after"], "public_only": True})
    if op == "close":
        return app("close", {"ending": to_wire({k: v for k, v in args.items() if k != "self" and v is not None})})


def wait_tasks(handles, timeout):
    """Use the general wait door if the collection includes an app watch."""
    if not any(hasattr(handle, "_session_task_ref") for handle in handles):
        return None
    if timeout is not None and (
        isinstance(timeout, bool) or not isinstance(timeout, (int, float))
        or not isfinite(timeout) or timeout < 0
    ):
        raise ValueError("Give a finite, nonnegative number of seconds.")

    from vis_session import _tools

    refs = []
    for handle in handles:
        if hasattr(handle, "_session_task_ref"):
            refs.append(handle._session_task_ref())
        elif hasattr(handle, "_ref"):
            refs.append(handle._ref())
        else:
            raise TypeError("wait takes Tasks of this session.")

    def observed(answer):
        if (fault := answer.get("__vis_file_error__")) is not None:
            cls = TypeError if fault["kind"] == "TypeError" else ValueError
            raise cls(fault["message"])
        done = {handles[i] for i in answer["done"]}
        pending = {handles[i] for i in answer["pending"]}
        for handle in done:
            # Update both wrapper types with their current public state.
            if hasattr(handle, "_session_task_ref"):
                handle.done()
            else:
                handle._set_snapshot(handle.snapshot())
        return done, pending

    door = _tools.get("session.task_wait")
    if door is None:
        from blockether.vis.errors import NotSupported

        raise NotSupported("This session does not provide task_wait.")
    return door(refs, "first", timeout_ms=None if timeout is None else ceil(timeout * 1000)).map(observed)


def watch_type(namespace):
    """Keep app watches as awaitable Tasks, not worker threads."""
    import asyncio

    class WatchTask(namespace["HostTask"]):
        def __init__(self, view, handle):
            super().__init__(handle["id"], "view.changed()")
            self.handle = handle
            self.view = ref(view)

        def _session_task_ref(self):
            return self.handle

        def _wire_reference(self):
            return None

        def _checkpoint_ref(self):
            raise TypeError("App watches cannot cross a worker restart.")

        def _invoke(self, operation, *args, **kwargs):
            from vis_session_sdk import SessionSDK

            return SessionSDK._invoke(operation, *args, **kwargs)

        def _request(self, **options):
            if self._outcome is None:
                answer = self._invoke("task_operation", self.handle, "snapshot")
                if answer["state"] != "running":
                    if "value" in answer:
                        value = answer["value"]
                        view = self.view()
                        answer["value"] = view._watch_ready(value) if view is not None else value["readiness"]
                    self._outcome = answer
                    self._notify()
                return answer
            return self._outcome

        async def _wait(self, *, read, observe=False):
            while not self.done():
                await asyncio.sleep(0.02)
            return self._value() if read else self._outcome["state"]

        def cancel(self, msg=None):
            return self._invoke("task_operation", self.handle, "cancel")

        def cancelling(self):
            return self._request().get("cancelling", 0)

        def uncancel(self):
            return 0

        def set_name(self, name):
            self._host_name = str(name)

    return namespace["__vis_host_task_type__"](WatchTask)
