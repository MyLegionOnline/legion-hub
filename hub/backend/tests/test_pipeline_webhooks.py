"""Pipeline webhook config, paths, filters and signatures (internal design notes E9)."""

from __future__ import annotations

import uuid

import pytest

from app.core.pipelines import webhooks as wh


def test_normalize_defaults():
    cfg = wh.normalize_config({})
    assert cfg == {"auth": "hmac", "filters": [], "input_map": {}, "idempotency_path": None,
                   "max_runs_per_hour": wh.DEFAULT_MAX_RUNS_PER_HOUR, "input": {}}


def test_normalize_full():
    cfg = wh.normalize_config({
        "auth": "token",
        "filters": [
            {"path": "$headers.X-GitHub-Event", "op": "eq", "value": "pull_request"},
            {"path": "action", "op": "in", "value": ["opened", "reopened"]},
            {"path": "pull_request.draft", "op": "exists"},
            {"path": "pull_request.title", "op": "regex", "value": "^feat"},
        ],
        "input_map": {"pr": "pull_request.number", "event": "$"},
        "idempotency_path": "$headers.X-GitHub-Delivery",
        "max_runs_per_hour": 5,
        "input": {"repo": "x"},
    })
    assert cfg["auth"] == "token" and len(cfg["filters"]) == 4
    assert cfg["filters"][2]["value"] is True  # exists defaults to true
    assert cfg["input_map"] == {"pr": "pull_request.number", "event": "$"}


@pytest.mark.parametrize("raw, fragment", [
    ({"auth": "basic"}, "auth"),
    ({"filters": [{"path": "", "op": "eq", "value": 1}]}, "path is required"),
    ({"filters": [{"path": "a", "op": "gt", "value": 1}]}, "op is one of"),
    ({"filters": [{"path": "a", "op": "eq", "value": {"x": 1}}]}, "eq compares"),
    ({"filters": [{"path": "a", "op": "in", "value": []}]}, "in takes"),
    ({"filters": [{"path": "a", "op": "regex", "value": "("}]}, "does not compile"),
    ({"filters": [{"path": "$", "op": "exists"}]}, "not allowed here"),
    ({"filters": [{"path": "a..b", "op": "exists"}]}, "not a path"),
    ({"filters": [{"path": "$foo", "op": "exists"}]}, "starts with"),
    ({"filters": [{"path": "$headers.bad header", "op": "exists"}]}, "header name"),
    ({"filters": [{"path": "a", "op": "exists"}] * 21}, "at most"),
    ({"input_map": {"1bad": "a"}}, "not a field name"),
    ({"input_map": {"x": "a"}, "input": [1]}, "must be an object"),
    ({"idempotency_path": "$"}, "not allowed here"),
    ({"max_runs_per_hour": 0}, "max_runs_per_hour"),
    ({"max_runs_per_hour": 1000}, "max_runs_per_hour"),
    ({"max_runs_per_hour": True}, "max_runs_per_hour"),
])
def test_normalize_errors(raw, fragment):
    with pytest.raises(wh.WebhookConfigError) as err:
        wh.normalize_config(raw)
    assert any(fragment in e for e in err.value.errors), err.value.errors


PAYLOAD = {
    "action": "opened",
    "number": 7,
    "pull_request": {"title": "feat: webhooks", "draft": False, "labels": [{"name": "bot"}]},
    "commits": [{"id": "a1"}, {"id": "b2"}],
}
HEADERS = {"x-github-event": "pull_request", "x-github-delivery": "d-1", "x-count": "7"}


def test_lookup():
    assert wh.lookup(PAYLOAD, HEADERS, "$") is PAYLOAD
    assert wh.lookup(PAYLOAD, HEADERS, "pull_request.labels.0.name") == "bot"
    assert wh.lookup(PAYLOAD, HEADERS, "commits.1.id") == "b2"
    assert wh.lookup(PAYLOAD, HEADERS, "commits.5.id") is wh._MISSING
    assert wh.lookup(PAYLOAD, HEADERS, "action.x") is wh._MISSING
    assert wh.lookup(PAYLOAD, HEADERS, "$headers.X-GitHub-Event") == "pull_request"
    assert wh.lookup(PAYLOAD, HEADERS, "$headers.x-missing") is wh._MISSING


@pytest.mark.parametrize("cond, ok", [
    ({"path": "action", "op": "eq", "value": "opened"}, True),
    ({"path": "action", "op": "eq", "value": "closed"}, False),
    ({"path": "number", "op": "eq", "value": 7}, True),
    ({"path": "number", "op": "eq", "value": 7.0}, True),
    ({"path": "$headers.x-count", "op": "eq", "value": 7}, True),  # header text vs number
    ({"path": "pull_request.draft", "op": "eq", "value": False}, True),
    ({"path": "pull_request.draft", "op": "eq", "value": "false"}, True),
    ({"path": "pull_request", "op": "eq", "value": "x"}, False),  # an object never equals
    ({"path": "action", "op": "in", "value": ["opened", "reopened"]}, True),
    ({"path": "action", "op": "in", "value": ["closed"]}, False),
    ({"path": "pull_request.draft", "op": "exists", "value": True}, True),
    ({"path": "pull_request.merged", "op": "exists", "value": True}, False),
    ({"path": "pull_request.merged", "op": "exists", "value": False}, True),
    ({"path": "pull_request.title", "op": "regex", "value": "^feat:"}, True),
    ({"path": "pull_request.title", "op": "regex", "value": "^fix:"}, False),
    ({"path": "missing", "op": "regex", "value": "."}, False),
])
def test_filters(cond, ok):
    cfg = wh.normalize_config({"filters": [cond]})
    failed = wh.failed_filter(cfg["filters"], PAYLOAD, HEADERS)
    assert (failed is None) is ok
    if not ok:
        assert failed == f"{cond['path']} {cond['op']}"


def test_build_input():
    cfg = wh.normalize_config({"input": {"repo": "x", "pr": 0},
                               "input_map": {"pr": "number", "missing": "nope", "who": "$headers.x-github-event"}})
    assert wh.build_input(cfg, PAYLOAD, HEADERS) == {"repo": "x", "pr": 7, "who": "pull_request"}
    plain = wh.normalize_config({"input": {"repo": "x"}})
    assert wh.build_input(plain, PAYLOAD, HEADERS) == {"repo": "x"}


def test_delivery_id():
    assert wh.delivery_id(wh.normalize_config({}), PAYLOAD, HEADERS) == (False, None)
    cfg = wh.normalize_config({"idempotency_path": "$headers.x-github-delivery"})
    assert wh.delivery_id(cfg, PAYLOAD, HEADERS) == (True, "d-1")
    cfg = wh.normalize_config({"idempotency_path": "number"})
    assert wh.delivery_id(cfg, PAYLOAD, HEADERS) == (True, "7")
    cfg = wh.normalize_config({"idempotency_path": "pull_request"})
    assert wh.delivery_id(cfg, PAYLOAD, HEADERS) == (True, None)  # not a plain value
    cfg = wh.normalize_config({"idempotency_path": "long"})
    configured, key = wh.delivery_id(cfg, {"long": "x" * 500}, {})
    assert configured and key.startswith("sha256:") and len(key) < wh.MAX_DELIVERY_ID_LEN


def test_verify_hmac_and_token():
    body = b'{"a":1}'
    sig = wh.sign("k3y", body)
    assert sig.startswith("sha256=")
    assert wh.verify("hmac", body, {"x-legion-signature-256": sig}, "k3y")
    assert wh.verify("hmac", body, {"x-hub-signature-256": sig}, "k3y")
    assert not wh.verify("hmac", body + b" ", {"x-legion-signature-256": sig}, "k3y")
    assert not wh.verify("hmac", body, {"x-legion-signature-256": sig}, "other")
    assert not wh.verify("hmac", body, {"x-legion-webhook-token": "k3y"}, "k3y")  # token not accepted
    assert not wh.verify("hmac", body, {}, "k3y")
    assert wh.verify("token", body, {"x-legion-webhook-token": "k3y"}, "k3y")
    assert wh.verify("token", body, {"x-gitlab-token": "k3y"}, "k3y")
    assert wh.verify("token", body, {"authorization": "Bearer k3y"}, "k3y")
    assert not wh.verify("token", body, {"authorization": "Bearer nope"}, "k3y")
    assert not wh.verify("token", body, {"x-legion-signature-256": sig}, "k3y")
    assert not wh.verify("token", body, {"x-legion-webhook-token": ""}, "")


def test_request_limiter():
    lim = wh.RequestLimiter(per_minute=3)
    tid = uuid.uuid4()
    assert all(lim.allow(tid, now=100.0 + i) for i in range(3))
    assert not lim.allow(tid, now=103.0)
    assert lim.allow(uuid.uuid4(), now=103.0)  # per trigger
    assert lim.allow(tid, now=161.0)  # the first hit left the minute


def test_secret_shape():
    a, b = wh.new_secret(), wh.new_secret()
    assert a != b and a.startswith("lwh_") and len(a) > 40
