"""Run legacy evaluation route methods in the SDK without a gateway request."""

from __future__ import annotations

import json

from blockether.vis._wire import to_wire
from blockether.vis.errors import GatewayError, NotSupported

from ._transport import Response, _duration

_PREFIX = "/v1/evals/"
_MAX_BODY_CHARS = 64 * 1024 * 1024


def eval_operation(method: str, route: str) -> str | None:
    """Return the operation of an evaluation route, or None for other routes."""
    if method == "POST" and route.startswith(_PREFIX):
        return route.removeprefix(_PREFIX)
    return None


def eval_response(operation: str, *, body: object, timeout: float | None) -> Response:
    """Return the old route result shape after local evaluation."""
    if operation == "leaderboard":
        raise NotSupported(
            "Use blockether.vis.evals.read_leaderboard to access Harbor Hub."
        )
    if timeout is not None:
        _duration(timeout)

    from blockether.vis.evals._gateway import handle_local

    # Use the same JSON input and size bound as the HTTP route.
    data = json.dumps(to_wire(body), allow_nan=False)
    if len(data) > _MAX_BODY_CHARS:
        raise GatewayError(413, "payload-too-large")
    answer = handle_local(operation, json.loads(data))
    if "error" in answer:
        raise GatewayError(400, "invalid-evals-request")
    return Response(
        200,
        json.dumps(answer["result"], allow_nan=False).encode(),
        {"Content-Type": "application/json"},
    )
