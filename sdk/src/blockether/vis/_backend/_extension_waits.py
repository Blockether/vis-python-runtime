"""Wait for a call-owned input receipt without blocking the async handler."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import Any

Invoke = Callable[[str, Any], Any]


@contextmanager
def _input_receipt(invoke: Invoke, request: Any) -> Iterator[Callable[[int], Any]]:
    service = "input-cancel"
    receipt = invoke(service, {"op": "open", "request": request})["id"]

    def poll(wait_ms: int) -> Any:
        return invoke(service, {"op": "poll", "id": receipt, "wait_ms": wait_ms})

    try:
        yield poll
    except (Exception, KeyboardInterrupt, asyncio.CancelledError):
        with suppress(Exception):
            invoke(service, {"op": "cancel", "id": receipt})
        raise


def input_answer(invoke: Invoke, request: Any) -> Any:
    with _input_receipt(invoke, request) as poll:
        while (answer := poll(1000)) is None:
            pass
        return answer


async def ainput(invoke: Invoke, request: Any) -> Any:
    with _input_receipt(invoke, request) as poll:
        while (answer := poll(0)) is None:
            await asyncio.sleep(0.05)
        return answer
