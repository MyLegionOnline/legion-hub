"""Chain trigger config, event and decisions
(internal design notes E0)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.core.pipelines import chain
from app.core.pipelines import runs as engine
from app.models.pipeline import TRIGGER_CRON, TRIGGER_PIPELINE
from app.models.task import TaskState

SOURCE = str(uuid.uuid4())


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def test_normalize_defaults():
    cfg = chain.normalize_config({"source_pipeline_id": SOURCE})
    assert cfg == {
        "source_pipeline_id": SOURCE, "statuses": ["succeeded"], "filters": [],
        "input_map": {}, "max_runs_per_hour": chain.DEFAULT_MAX_RUNS_PER_HOUR, "input": {},
    }


def test_normalize_full():
    cfg = chain.normalize_config({
        "source_pipeline_id": f"  {SOURCE.upper()} ",
        "statuses": ["failed", "succeeded"],
        "filters": [
            {"path": "outputs.check.ok", "op": "eq", "value": False},
            {"path": "run.nodes_by_key.repair.status", "op": "in", "value": ["not_taken", "completed"]},
            {"path": "outputs.check.problems.0", "op": "exists"},
        ],
        "input_map": {"problems": "outputs.check.problems", "report": "run", "all": "outputs"},
        "max_runs_per_hour": 5,
        "input": {"channel": "ops"},
    })
    assert cfg["source_pipeline_id"] == SOURCE
    assert cfg["statuses"] == ["succeeded", "failed"]  # stable order
    assert len(cfg["filters"]) == 3 and cfg["filters"][2]["value"] is True
    assert cfg["input_map"] == {"problems": "outputs.check.problems", "report": "run", "all": "outputs"}
    assert cfg["max_runs_per_hour"] == 5 and cfg["input"] == {"channel": "ops"}


@pytest.mark.parametrize("raw, fragment", [
    ({}, "source_pipeline_id"),
    ({"source_pipeline_id": "not-a-uuid"}, "source_pipeline_id"),
    ({"source_pipeline_id": SOURCE, "statuses": []}, "statuses"),
    ({"source_pipeline_id": SOURCE, "statuses": "succeeded"}, "statuses"),
    ({"source_pipeline_id": SOURCE, "statuses": ["skipped"]}, "statuses"),
    ({"source_pipeline_id": SOURCE, "filters": [{"path": "check.ok", "op": "eq", "value": 1}]},
     "starts with 'run' or 'outputs'"),
    ({"source_pipeline_id": SOURCE, "filters": [{"path": "$headers.X", "op": "exists"}]},
     "starts with 'run' or 'outputs'"),
    ({"source_pipeline_id": SOURCE, "filters": [{"path": "outputs", "op": "exists"}]},
     "name a field"),
    ({"source_pipeline_id": SOURCE, "filters": [{"path": "outputs..x", "op": "exists"}]},
     "is not a path"),
    ({"source_pipeline_id": SOURCE, "filters": [{"path": "run.status", "op": "gt", "value": 1}]},
     "op is one of"),
    ({"source_pipeline_id": SOURCE, "input_map": {"bad-key": "run.status"}}, "not a field name"),
    ({"source_pipeline_id": SOURCE, "input_map": {"x": "$"}}, "starts with 'run' or 'outputs'"),
    ({"source_pipeline_id": SOURCE, "input_map": ["run.status"]}, "event path"),
    ({"source_pipeline_id": SOURCE, "max_runs_per_hour": 0}, "max_runs_per_hour"),
    ({"source_pipeline_id": SOURCE, "max_runs_per_hour": True}, "max_runs_per_hour"),
    ({"source_pipeline_id": SOURCE, "input_map": {"x": "run.status"}, "input": "text"},
     "input: must be an object"),
])
def test_normalize_errors(raw, fragment):
    with pytest.raises(chain.ChainConfigError) as exc:
        chain.normalize_config(raw)
    assert any(fragment in e for e in exc.value.errors), exc.value.errors


def test_normalize_rejects_self():
    with pytest.raises(chain.ChainConfigError) as exc:
        chain.normalize_config({"source_pipeline_id": SOURCE}, def_id=uuid.UUID(SOURCE))
    assert "cannot run after itself" in str(exc.value)


def test_config_from_defaults():
    trig = SimpleNamespace(config={"source_pipeline_id": SOURCE})
    cfg = chain.config_from(trig)
    assert cfg["statuses"] == ["succeeded"] and cfg["filters"] == []
    assert cfg["max_runs_per_hour"] == chain.DEFAULT_MAX_RUNS_PER_HOUR and cfg["input"] == {}


# ---------------------------------------------------------------------------
# event
# ---------------------------------------------------------------------------


SPEC = {"nodes": [
    {"key": "check", "type": "agent", "role": "ops", "prompt": "check"},
    {"key": "notify", "type": "agent", "role": "ops", "depends_on": ["check"],
     "when": "nodes.check.output.ok", "prompt": "notify"},
    {"key": "repair", "type": "agent", "role": "ops", "depends_on": ["check"],
     "when": "not nodes.check.output.ok", "prompt": "repair"},
    {"key": "review", "type": "approval", "depends_on": ["repair"]},
    {"key": "fix", "type": "group", "for_each": "nodes.check.output.problems",
     "nodes": [{"key": "fix_one", "type": "agent", "role": "ops", "prompt": "{{ item }}"}]},
    {"key": "late", "type": "agent", "role": "ops", "depends_on": ["fix"], "prompt": "x"},
]}


def _report():
    return {
        "schema": 1, "pipeline": "Site check", "pipeline_id": SOURCE, "run_id": "r1",
        "status": "succeeded", "trigger": {"type": "manual", "by": None},
        "nodes": [
            {"key": "check", "group": None, "item": None, "status": "completed", "reason": None},
            {"key": "notify", "group": None, "item": None, "status": "not_taken", "reason": None},
            {"key": "repair", "group": None, "item": None, "status": "completed", "reason": None},
            {"key": "review", "group": None, "item": None, "status": "completed",
             "reason": None, "decision": "approve"},
            {"key": "fix_one", "group": "fix", "item": 0, "status": "completed", "reason": None},
            {"key": "late", "group": None, "item": None, "status": "skipped",
             "reason": "dependency_failed"},
        ],
        "counts": {"completed": 4}, "cost": {"usd": 0.01, "tokens": 10},
    }


def test_make_event_shape():
    state = {"nodes": {"fix": {"status": "materialized"}, "notify": {"status": "not_taken"}}}
    outputs = {"check": {"ok": False, "problems": ["disk"]}, "notify": None, "repair": {"done": True},
               "review": None, "fix": [{"item_index": 0, "output": {"fixed": "disk"}}], "late": None}
    event = chain.make_event(_report(), SPEC, state, outputs)
    assert "nodes" not in event["run"] and event["run"]["status"] == "succeeded"
    by_key = event["run"]["nodes_by_key"]
    assert list(by_key) == ["check", "notify", "repair", "review", "fix", "late"]
    assert by_key["notify"] == {"status": "not_taken"}
    assert by_key["review"] == {"status": "completed", "decision": "approve"}
    assert by_key["fix"] == {"status": "materialized"}  # a group: from run.state
    assert by_key["late"] == {"status": "skipped", "reason": "dependency_failed"}
    assert event["outputs"] is outputs


def test_make_event_node_without_row_or_state_is_pending():
    event = chain.make_event({"status": "cancelled", "nodes": []}, SPEC, {}, {})
    assert event["run"]["nodes_by_key"]["check"] == {"status": "pending"}


def test_event_size_cap():
    small = chain.make_event(_report(), SPEC, {}, {"check": {"ok": True}})
    assert chain.check_event_size(small) < chain.MAX_EVENT_BYTES
    big = chain.make_event(_report(), SPEC, {}, {"check": {"text": "\u044f" * chain.MAX_EVENT_BYTES}})
    with pytest.raises(chain.EventTooLarge) as exc:
        chain.check_event_size(big)
    assert exc.value.size > chain.MAX_EVENT_BYTES


# ---------------------------------------------------------------------------
# node outputs (engine)
# ---------------------------------------------------------------------------


def _task(key, state=TaskState.COMPLETED, output=None, item=None, stop_reason=None, minute=0):
    from datetime import datetime, timezone
    return SimpleNamespace(
        id=uuid.uuid4(), pipeline_node_key=key, pipeline_item_index=item, state=state,
        output=output, stop_reason=stop_reason,
        created_at=datetime(2026, 12, 20, 9, minute, tzinfo=timezone.utc),
    )


def test_node_outputs_reads_like_prompts():
    run = SimpleNamespace(
        input={}, state={"nodes": {"notify": {"status": engine.NODE_NOT_TAKEN},
                                   "fix": {"status": "materialized", "items": ["disk", "cpu"]}}},
    )
    tasks = [
        _task("check", output={"ok": False, "problems": ["disk", "cpu"]}),
        _task("repair", state=TaskState.FAILED, output={"partial": 1}, minute=1),
        _task("review", state=TaskState.APPROVED, minute=2),
        _task("fix_one", output={"fixed": "disk"}, item=0, minute=3),
        _task("fix_one", state=TaskState.FAILED, output={"x": 1}, item=1, minute=4),
    ]
    out = engine.node_outputs(run, SPEC, tasks)
    assert out["check"] == {"ok": False, "problems": ["disk", "cpu"]}
    assert out["notify"] is None          # not taken
    assert out["repair"] is None          # failed
    assert out["review"] is None          # approval: no output, decision is in nodes_by_key
    assert out["fix"] == [{"item_index": 0, "output": {"fixed": "disk"}},
                          {"item_index": 1, "output": None}]
    assert out["late"] is None            # no task


# ---------------------------------------------------------------------------
# decisions
# ---------------------------------------------------------------------------


def _event():
    return chain.make_event(_report(), SPEC, {}, {"check": {"ok": False, "problems": ["disk"]}})


def test_skip_reason_status_and_filters():
    cfg = chain.normalize_config({
        "source_pipeline_id": SOURCE, "statuses": ["succeeded", "partial"],
        "filters": [{"path": "outputs.check.ok", "op": "eq", "value": False}],
    })
    assert chain.skip_reason(cfg, "succeeded", _event()) is None
    assert chain.skip_reason(cfg, "failed", _event()) == (chain.RESULT_STATUS, "failed")
    ok_event = chain.make_event(_report(), SPEC, {}, {"check": {"ok": True}})
    assert chain.skip_reason(cfg, "partial", ok_event) == (chain.RESULT_FILTERED, "outputs.check.ok eq")


def test_skip_reason_filters_on_branch_status():
    cfg = chain.normalize_config({
        "source_pipeline_id": SOURCE,
        "filters": [{"path": "run.nodes_by_key.notify.status", "op": "eq", "value": "not_taken"},
                    {"path": "run.nodes_by_key.review.decision", "op": "eq", "value": "approve"}],
    })
    assert chain.skip_reason(cfg, "succeeded", _event()) is None


def test_build_input_maps_event():
    cfg = chain.normalize_config({
        "source_pipeline_id": SOURCE, "input": {"channel": "ops"},
        "input_map": {"problems": "outputs.check.problems", "status": "run.status",
                      "missing": "outputs.nope.x"},
    })
    assert chain.build_input(cfg, _event()) == {
        "channel": "ops", "problems": ["disk"], "status": "succeeded",
    }


def test_build_input_static_only():
    cfg = chain.normalize_config({"source_pipeline_id": SOURCE, "input": {"a": 1}})
    assert chain.build_input(cfg, _event()) == {"a": 1}


@pytest.mark.parametrize("trigger_type, payload, depth", [
    ("manual", None, 0),
    (TRIGGER_CRON, {"depth": 5}, 0),         # only chain runs carry a depth
    (TRIGGER_PIPELINE, {"depth": 2}, 2),
    (TRIGGER_PIPELINE, {}, 1),               # a chain run without one counts as 1
    (TRIGGER_PIPELINE, {"depth": True}, 1),
])
def test_depth(trigger_type, payload, depth):
    run = SimpleNamespace(trigger_type=trigger_type, trigger_payload=payload)
    assert chain.source_depth(run) == depth
    assert chain.next_depth(run) == depth + 1


def test_depth_limit_is_three_hops():
    # manual A (0) → B (1) → C (2) → D (3); D's run would start E at 4.
    assert chain.next_depth(SimpleNamespace(trigger_type=TRIGGER_PIPELINE,
                                            trigger_payload={"depth": 3})) > chain.MAX_DEPTH


def test_keys_and_payload():
    tid, rid, did = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    assert chain.idempotency_key(tid, rid) == f"pipeline:{tid}:{rid}"
    source = SimpleNamespace(id=rid, def_id=did, status="partial")
    assert chain.trigger_payload(tid, source, 2) == {
        "trigger_id": str(tid), "source_run_id": str(rid), "source_pipeline_id": str(did),
        "source_status": "partial", "depth": 2,
    }


# --- E2: loops ---------------------------------------------------------------


def test_find_loop():
    import uuid as _u

    a, b, c, d = (_u.uuid4() for _ in range(4))
    edges = [(a, b, None), (b, c, None)]
    assert chain.find_loop(edges, c, a) == [c, a, b, c]
    assert chain.find_loop(edges, b, a) == [b, a, b]
    assert chain.find_loop(edges, a, a) == [a, a]
    assert chain.find_loop(edges, a, c) is None       # A → C next to A → B → C
    assert chain.find_loop(edges, d, a) is None
    assert chain.find_loop([], a, b) is None
    names = {a: "A", b: "B", c: "C"}
    assert chain.loop_message([c, a, b, c], names) == "trigger would form a loop: C → A → B → C"


# ---------------------------------------------------------------------------
# E3: ChatMaster
# ---------------------------------------------------------------------------


def test_describe():
    config = chain.normalize_config({"source_pipeline_id": str(uuid.uuid4()),
                                     "statuses": ["partial", "succeeded"],
                                     "filters": [{"path": "outputs.check.ok", "op": "eq", "value": False}],
                                     "input_map": {"p": "outputs.check.problems"}})
    assert chain.describe(config, "Site check") == (
        "after 'Site check' ends succeeded/partial, 1 filter(s), input from its run (input_map), "
        "at most 20 runs/hour")
    plain = chain.describe({"source_pipeline_id": "x"}, None)
    assert plain == "after pipeline x ends succeeded, at most 20 runs/hour"


def test_propose_tool_schema_knows_chain_triggers():
    from app.core.tools import REGISTRY

    props = REGISTRY.get("pipeline_trigger_propose").input_schema["properties"]
    assert "pipeline_finished" in props["type"]["enum"]
    assert props["statuses"]["items"]["enum"] == list(chain.CHAIN_STATUSES)
    assert "source_pipeline" in props
    assert "outputs." in props["input_map"]["description"]


def test_change_lines_name_chain_triggers():
    from app.core.pipelines.card_outcomes import trigger_change_lines

    state = {"p": "Record", "t": "pipeline_finished", "s": "a", "k": "",
             "d": "on, after 'Site check' ends succeeded, at most 20 runs/hour"}
    lines = trigger_change_lines({}, {"t1": state})
    assert lines == ["- new chain trigger t1 of pipeline 'Record': "
                     "on, after 'Site check' ends succeeded, at most 20 runs/hour."]
