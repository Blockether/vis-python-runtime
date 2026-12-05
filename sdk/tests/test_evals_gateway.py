"""Tests for the gateway operations of blockether.vis.evals."""

import asyncio
import json

import pytest
from blockether.vis import AsyncClient, Client, errors
from blockether.vis._backend._transport import _OPERATIONS
from blockether.vis._contracts import validate
from blockether.vis.evals import _gateway
from blockether.vis.evals._gateway import OPERATIONS, handle, plain
from test_evals_bench import summary


def roundtrip(operation, body):
    """Send the body and the answer through JSON, as the gateway does."""
    return json.loads(json.dumps(handle(operation, json.loads(json.dumps(body)))))


def test_operations_are_the_gateway_routes():
    assert sorted(OPERATIONS) == [
        "agreement",
        "compare",
        "diagnose",
        "labels",
        "leaderboard",
        "report",
    ]


def test_report_gives_the_score_as_json():
    result = roundtrip("report", {"summary": summary()})["result"]
    assert result["solved_tasks"] == 2
    assert {row["outcome"]: row["count"] for row in result["outcomes"]}["solved"] == 2


def test_diagnose_and_labels_check_the_human_causes():
    labels = {"gamma__0102": {"cause": "agent-timeout"}}
    diagnosis = roundtrip("diagnose", {"summary": summary(), "labels": labels})
    assert diagnosis["result"]["findings"]
    check = roundtrip("labels", {"summary": summary(), "labels": labels})["result"]
    assert check["labelled"] == 1


def side(passed):
    return [
        {"task": f"t{n}", "agent": "vis", "model": "m", "passed": p, "runs": 1}
        for n, p in enumerate(passed)
    ]


def test_compare_pairs_the_cases():
    result = roundtrip(
        "compare", {"baseline": side([0] * 20), "candidate": side([1] * 20)}
    )["result"]
    assert result["paired_cases"] == 20
    assert result["verdict"] == "better"
    same = side([1] * 60)
    body = {"baseline": same, "candidate": same, "margin_points": 5}
    result = roundtrip("compare", body)["result"]
    assert (result["verdict"], result["margin_points"]) == ("equivalent", 5.0)


def test_agreement_gives_the_kappa_advice():
    items = [{"name": f"i{n}", "automatic": "pass", "human": "pass"} for n in range(3)]
    result = roundtrip("agreement", {"items": items})["result"]
    assert result["labelled"] == 3
    assert result["advice"]


def test_leaderboard_reads_every_page(monkeypatch):
    replies = [
        {
            "leaderboard": {"title": "Terminal-Bench 2.0"},
            "rows": [],
            "pagination": {"total_pages": 1},
        }
    ]
    monkeypatch.setattr(
        "blockether.vis.evals.leaderboard._post_json", lambda url, body: replies.pop()
    )
    body = {"package": "terminal-bench/terminal-bench", "name": "2-0-0"}
    result = roundtrip("leaderboard", body)["result"]
    assert result["title"] == "Terminal-Bench 2.0"
    assert result["vis"] is None


@pytest.mark.parametrize(
    ("operation", "body", "message"),
    [
        ("missing", {}, "Unknown evaluation operation"),
        ("report", [], "must be a JSON object"),
        ("report", {}, "`summary` must be an object"),
        ("compare", {"baseline": [{}], "candidate": []}, "needs task, agent"),
        ("compare", {"baseline": [], "candidate": [], "margin_points": "5"}, "number"),
        ("agreement", {"items": [{"name": "x"}]}, "needs name, automatic"),
        ("leaderboard", {"name": "1-0-0"}, "`package` is required"),
        ("leaderboard", {"package": "org/bench"}, "`name` is required"),
    ],
)
def test_invalid_bodies_give_an_error(operation, body, message):
    assert message in handle(operation, body)["error"]


def test_plain_converts_results_to_json_values():
    assert plain({1: (float("nan"), _gateway.PurePath("a/b"))}) == {"1": [None, "a/b"]}


@pytest.mark.parametrize(
    ("operation", "body"),
    [
        ("report", {"summary": summary()}),
        ("diagnose", {"summary": summary()}),
        (
            "labels",
            {
                "summary": summary(),
                "labels": {"gamma__0102": {"cause": "agent-timeout"}},
            },
        ),
        ("compare", {"baseline": side([0] * 20), "candidate": side([1] * 20)}),
        ("agreement", {"items": [{"name": "a", "automatic": "yes", "human": "yes"}]}),
    ],
)
def test_sync_and_async_client_evals_match_the_gateway_result_without_io(
    operation, body, monkeypatch
):
    def no_io(*args, **kwargs):
        pytest.fail("A local evaluation must not call the gateway")

    expected = roundtrip(operation, body)["result"]
    name = f"post_evals_{operation}"
    schema = _OPERATIONS[("POST", f"/v1/evals/{operation}")]["response_schema"]
    validate("gateway", schema, expected)
    client = Client.gateway("http://127.0.0.1:1")
    monkeypatch.setattr(client, "_request", no_io)
    try:
        assert getattr(client.routes, name)(body=body) == expected
    finally:
        client.close()

    async def check():
        client = AsyncClient.gateway("http://127.0.0.1:1")
        monkeypatch.setattr(client, "_arequest", no_io)
        try:
            assert await getattr(client.routes, name)(body=body) == expected
        finally:
            await client.close()

    asyncio.run(check())


def test_local_routes_keep_typed_errors_and_do_not_fetch_the_leaderboard(monkeypatch):
    def no_io(*args, **kwargs):
        pytest.fail("The SDK route must not use the network")

    monkeypatch.setattr("blockether.vis.evals.leaderboard._post_json", no_io)
    client = Client.gateway("http://127.0.0.1:1")
    monkeypatch.setattr(client, "_request", no_io)
    try:
        with pytest.raises(errors.GatewayError) as invalid:
            client.routes.post_evals_compare(body={"baseline": [{}], "candidate": []})
        assert (invalid.value.status, invalid.value.code) == (
            400,
            "invalid-evals-request",
        )
        with pytest.raises(errors.NotSupported, match="read_leaderboard"):
            client.routes.post_evals_leaderboard(
                body={"package": "org/bench", "name": "1-0-0"}
            )
    finally:
        client.close()


def test_local_request_size_is_bounded_before_computation(monkeypatch):
    def no_compute(*args, **kwargs):
        pytest.fail("A large request must not reach the evaluation")

    monkeypatch.setattr("blockether.vis._backend._eval_routes._MAX_BODY_CHARS", 20)
    monkeypatch.setattr(_gateway, "handle_local", no_compute)
    client = Client.gateway("http://127.0.0.1:1")
    try:
        with pytest.raises(errors.GatewayError) as oversized:
            client.routes.post_evals_report(body={"summary": {"name": "x" * 20}})
        assert (oversized.value.status, oversized.value.code) == (
            413,
            "payload-too-large",
        )
    finally:
        client.close()
