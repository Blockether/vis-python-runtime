"""Check the runtime package SDK's call lifetime and wire payloads."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

import pytest
from blockether import vis
from blockether.vis import _contracts, aio, errors
from blockether.vis._backend._extension_services import ServiceBackend


def test_sdk_services_follow_the_active_call_only():
    backend = ServiceBackend()
    seen = []

    def exchange(call, service, payload):
        seen.append((call, service, payload))
        shape = _contracts.schema("extension-host")["x-vis-services"][service]
        assert not _contracts._local_problems(
            "extension-host", shape["payload"]["$ref"].split("/", 2)[2], payload
        )
        return None

    with pytest.raises(errors.NotBound):
        vis.state.get("message")
    with backend.activate("demo", {"call": "first"}, exchange):
        old = copy_context()
        assert vis.state.get("message", "missing") == "missing"
        asyncio.run(aio.state.set("message", {"text-with-dash": "Ada"}))
        with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(errors.NoCall):
            pool.submit(old.run, vis.state.get, "message").result()
    with pytest.raises(errors.NoCall):
        old.run(vis.state.get, "message")
    with backend.activate("demo", {"call": "next"}, exchange):
        with pytest.raises(errors.NoCall):
            old.run(vis.state.get, "message")
        assert vis.context.env("MISSING", "fallback") == "fallback"
    assert seen == [
        ("first", "state-get", {"key": "message"}),
        ("first", "state-set", {"key": "message", "value": {"text-with-dash": "Ada"}}),
        ("next", "env", "MISSING"),
    ]
