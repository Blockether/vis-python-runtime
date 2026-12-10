"""Exercise the SDK binding that runs inside a packaged session."""

import asyncio
from pathlib import Path

import pytest
from blockether import vis
from blockether.vis import aio


@pytest.fixture
def session_sdk(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "resources/vis-python")
    )
    from vis_session_sdk import SessionSDK

    return SessionSDK(
        {
            "HostTask": object,
            "__vis_host_task_type__": lambda cls: cls,
            "session": {"id": "test-session"},
        }
    )


def test_ask_uses_the_bound_session(monkeypatch, session_sdk):
    async def invoke(service, request):
        assert service == "ask_form"
        assert request["title"] == "Question"
        assert request["nodes"][0]["id"] == "value"
        assert request["timeout_ms"] == 125
        return {
            "is_submitted": True,
            "reason": "submitted",
            "request_id": "ask-1",
            "values": {"value": "Yes"},
        }

    monkeypatch.setattr(session_sdk, "_invoke", invoke)

    def block(_source):
        field = {"type": "plaintext", "id": "value", "name": "value"}
        answer = asyncio.run(aio.hitl.ask("Question", field, timeout=0.125))
        assert answer.is_submitted
        assert answer.reason == "submitted"
        assert answer.request_id == "ask-1"
        assert answer["value"] == "Yes"

    assert session_sdk.run(block, "") == {}


def test_sync_ask_is_not_available_in_a_session(monkeypatch, session_sdk):
    monkeypatch.setattr(
        session_sdk, "_invoke", lambda *_: pytest.fail("Opened an input form")
    )

    def block(_source):
        with pytest.raises(vis.errors.WrongClient, match="blockether.vis.aio"):
            vis.hitl.ask("Question")

    assert session_sdk.run(block, "") == {}


def test_ask_refuses_nested_validators_before_contacting_the_host(monkeypatch, session_sdk):
    monkeypatch.setattr(
        session_sdk, "_invoke", lambda *_: pytest.fail("Opened an input form")
    )

    def block(_source):
        field = {
            "type": "flex",
            "children": [
                {"type": "plaintext", "name": "value", "validate": lambda _: None}
            ],
        }
        with pytest.raises(vis.errors.NotSupported, match="cannot run a validator"):
            asyncio.run(aio.hitl.ask("Question", field))

    session_sdk.run(block, "")
