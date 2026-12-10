"""Bind the packaged SDK to the services admitted for the session block."""

import json
import sys
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path


class SessionSDK:
    def __init__(self, namespace):
        from blockether.vis._binding import Binding

        self.namespace = namespace
        self.binding = Binding(self, "host")
        self._watch_type = None

    @staticmethod
    def _invoke(service, *args, **kwargs):
        from blockether.vis import errors
        from vis_session import _tools

        call = _tools.get("session." + service)
        if call is None:
            raise errors.NotSupported("This session does not provide " + service + ".")
        reply = call._vis_sync(*args, **kwargs)
        fault = reply.get("__vis_file_error__") if isinstance(reply, dict) else None
        if fault is not None:
            cls = TypeError if fault["kind"] == "TypeError" else ValueError
            raise cls(fault["message"])
        return reply

    def contract_problems(self, name, definition, value):
        return self._invoke("view_problems", name, definition, value)

    @staticmethod
    def is_app(source):
        from blockether.vis._attachments import _app_media_type

        return isinstance(source, Mapping) and (
            source.get("placement") == "attachment"
            or source.get("media_type") == _app_media_type()
        )

    def _open_app(self, source, options, *, invoke=None):
        from blockether.vis._attachments import _app_media_type
        from blockether.vis._entities.view import _strip_validators
        from blockether.vis._wire import to_wire

        flush_ms = None
        if source.get("media_type") == _app_media_type():
            app = {"op": "state", "view_id": str(source.get("view_id") or "").strip()}
        else:
            view = dict(source)
            flush_ms = view.pop("flush_ms", None)
            if isinstance(view.get("nodes"), (list, tuple)):
                view["nodes"], validators = _strip_validators(view["nodes"])
                if validators:
                    raise ValueError("An attached view in this session does not take validators.")
            app = {"op": "open", "view": to_wire(view)}
        def opened(reply):
            return {"placement": "attachment", "_flush_ms": flush_ms, **reply["value"]}

        if invoke is not None:
            return invoke({"app": app}, options=options).map(opened)
        return opened(self._invoke("attach", {"app": app}, options=options))

    def attach(self, source, options, *, invoke):
        from blockether.vis import View

        return self._open_app(source, options, invoke=invoke).map(
            lambda wire: View._from_wire(wire, self.binding)
        )

    def watch(self, view):
        handle = self._invoke(
            "app_operation", view.id, "watch",
            options={"after": view._cursor, "after_seq": view._watch_seq},
        )
        if self._watch_type is None:
            # The watch Task type imports asyncio (about 15 ms). Make it at the first
            # watch, so that a worker that runs no block does not pay for it.
            from vis_session_views import watch_type

            self._watch_type = watch_type(self.namespace)
        return self._watch_type(view, handle)

    def media_fields(self, *args, **kwargs):
        from vis_session_views import media_fields

        return media_fields(self, *args, **kwargs)

    async def acall(self, operation, args, binding):
        return self.call(operation, args, binding)

    def call(self, operation, args, binding):
        from blockether.vis import errors

        if operation == "hitl.ask":
            from vis_session_input import ask

            return ask(self, args, binding)
        if operation != "View.attach":
            from vis_session_views import call

            return call(self, operation, args)
        if any(args.get(name) is not None for name in ("on_event", "on_reload", "session")):
            raise errors.NotSupported("View.attach only opens an app of this session without callbacks.")
        return self._open_app(args["app"], {})

    def run(self, runner, source):
        from blockether.vis._binding import bind
        from blockether.vis._wire import to_wire

        session_id = self.namespace.get("session", {}).get("id")
        self.binding = replace(self.binding, session_id=session_id)
        with bind(self.binding):
            value = runner(source)
        if value is None:
            return {}
        try:
            value = to_wire(value)
            if _fits(value) and len(json.dumps(value, allow_nan=False).encode()) <= 1024 * 1024:
                return {"value": value}
        except (ValueError, TypeError, RecursionError, OverflowError):
            pass
        return {}


def _fits(value):
    """Keep values within the session reply's JSON bounds."""
    if isinstance(value, dict):
        return len(value) <= 1024 and all(
            isinstance(key, str) and len(key) <= 256 and _fits(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return len(value) <= 1024 and all(_fits(item) for item in value)
    return value is None or isinstance(value, (str, bool, int, float))


def install(namespace, root):
    """Publish the SDK from the runtime package, when this package has one."""
    if not (Path(root) / "blockether" / "vis" / "__init__.py").is_file():
        return
    sys.path.insert(0, root)
    from blockether import vis
    from vis_session import _slots, _protect_bindings

    namespace.update(vis=vis, __vis_package_sdk__=SessionSDK(namespace))
    _slots.add("vis")
    _protect_bindings(namespace)
