"""Run extension SDK operations through the active runtime service call."""

from __future__ import annotations

import base64
import mimetypes
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import contextmanager
from threading import get_ident
from typing import Any

from blockether.vis import _attachments, _binding, errors
from blockether.vis._backend import Args
from blockether.vis._backend._host_routes import HostRoutes
from blockether.vis._backend._transport import Response
from blockether.vis._binding import Binding
from blockether.vis._wire import to_wire

_CONTEXT = {
    "context.workspace_root": "workspace-root",
    "context.workspace_files": "workspace-files",
    "context.project_root": "project-root",
    "context.call_env": "hook-env",
    "context.provider": "context-provider",
    "context.is_detached": "context-detached",
}


class ServiceBackend(HostRoutes):
    """Use one host call at a time, on the thread that owns the connection."""

    def __init__(self) -> None:
        self._service: Callable[[str, Any], Any] | None = None
        self._thread = get_ident()
        self._context: Mapping[str, Any] | None = None

    @contextmanager
    def activate(
        self, owner: str, request: Mapping[str, Any], exchange: Callable[..., Any]
    ) -> Iterator[None]:
        context = {**request.get("context", {}), "id": request.get("call")}
        call = context["id"]
        self._context = context
        self._service = lambda service, payload: exchange(call, service, payload)
        try:
            with _binding.bind(
                Binding(self, "host", owner, context.get("session_id"), call=context)
            ):
                yield
        finally:
            self._service = None
            self._context = None

    def _invoke(self, service: str, payload: Any = None) -> Any:
        # Async SDK calls use this same thread. Neither a copied context on a new
        # thread nor a retained SDK object can keep the connection after return.
        binding = _binding.current.get()
        if (
            self._service is None
            or get_ident() != self._thread
            or binding is None
            or binding.call is not self._context
        ):
            raise errors.NoCall(
                "A host service needs an active extension call on its owning thread."
            )
        return self._service(service, to_wire(payload))

    def log(self, level: str, message: str, owner: str | None) -> None:
        self._invoke("log", [level, message])

    def contract_problems(
        self, name: str, definition: str | None, value: Any
    ) -> list[str]:
        return self._invoke("contract-problems", [name, definition or "#", value])

    def request(
        self,
        method: str,
        route: str,
        *,
        path: Mapping[str, Any],
        query: Mapping[str, Any],
        body: Any = None,
        content: bytes | None = None,
        timeout: float | None = None,
    ) -> Response:
        frame = self._frame(
            method, route, path, query, body if content is None else content
        )
        return self._response(self._invoke("gateway-request", frame))

    async def arequest(self, method: str, route: str, **options: Any) -> Response:
        return self.request(method, route, **options)

    def _publish(self, args: Args) -> Any:
        source = args["source"]
        data, name, path = _attachments._attachment_value(source, args["filename"])
        payload = {
            "filename": name,
            "media_type": args["media_type"],
            "media_type_hint": mimetypes.guess_type(name)[0] if name else None,
            "kind": args["kind"],
            "audience": _attachments._attachment_audience(args["audience"] or "both"),
            "label": _attachments._attachment_caption(args["label"]),
        }
        if data is not None:
            if not data:
                raise ValueError("attach: empty payload.")
            payload["base64"] = base64.b64encode(data).decode("ascii")
        else:
            payload["path"] = path
        row = self._invoke(
            "attach",
            {key: value for key, value in payload.items() if value is not None},
        )
        return {
            key: value
            for key, value in row.items()
            if key not in {"display", "is_document"}
        }

    def _dispatch_service(self, op: str, args: Args, binding: Binding) -> Any:
        if op == "Setting.get":
            setting = args["self"]
            if setting["extension"] != binding.owner:
                raise errors.PermissionDenied(
                    "A setting must belong to this extension."
                )
            if (read := setting.get("read")) is not None:
                value = read(self._invoke("setting-root"))
                default = setting["default"] if value is None else value
                return self._invoke(
                    "setting", {"id": setting["name"], "default": default}
                )
            return self._invoke("setting", setting["name"])
        if op.startswith("state."):
            payload = {
                key: value for key, value in args.items() if key != "default"
            } or None
            value = self._invoke(op.replace(".", "-"), payload)
            return args.get("default") if value is None else value
        if op in _CONTEXT:
            return self._invoke(_CONTEXT[op])
        if op == "context.env":
            value = self._invoke("env", args["name"])
            return args["default"] if value is None else value
        if op == "activity.publish":
            return self._invoke("activity-publish", args["activity"].to_wire())
        if op == "Attachment.publish":
            return {"session_id": binding.session_id, **self._publish(args)}
        if op == "Attachment.show":
            if args["self"].get("session_id") != binding.session_id:
                raise errors.PermissionDenied(
                    "Show an attachment of the calling session."
                )
            value = self._invoke("attachment-show", [args["self"]["id"], None])
            return {
                "session_id": binding.session_id,
                **dict(
                    zip(("id", "filename", "media_type", "size"), value, strict=True)
                ),
            }
        if binding.call and binding.call.get("has_attachment_store"):
            if (
                op == "Attachment.read"
                and args["self"].get("session_id") == binding.session_id
            ):
                return base64.b64decode(
                    self._invoke("attachment-read", [args["self"]["id"], None]),
                    validate=True,
                )
            if args.get("session") == binding.session_id:
                if op == "Attachment.get":
                    target = _attachments._attachment_target(
                        "get_attachment", args["target"], args["version"]
                    )
                    row = self._invoke("attachment-get", list(target))
                    return {"session_id": binding.session_id, **row}
                if op == "Attachment.list" and args["turns"] is None:
                    rows = self._invoke("attachment-list", args["name"])
                    return [{"session_id": binding.session_id, **row} for row in rows]
        return _UNHANDLED

    def call(self, op: str, args: Args, binding: Binding) -> Any:
        self._admit(op)
        result = self._dispatch_service(op, args, binding)
        return super().call(op, args, binding) if result is _UNHANDLED else result

    async def acall(self, op: str, args: Args, binding: Binding) -> Any:
        self._admit(op)
        result = self._dispatch_service(op, args, binding)
        return (
            await super().acall(op, args, binding) if result is _UNHANDLED else result
        )

    def stream(self, op: str, args: Args, binding: Binding) -> Iterator[Any]:
        raise errors.NotSupported(
            "Streams are not available in package extension calls yet."
        )

    async def astream(
        self, op: str, args: Args, binding: Binding
    ) -> AsyncIterator[Any]:
        for item in self.stream(op, args, binding):
            yield item


_UNHANDLED = object()
