"""ChatMaster's note on trigger changes between its turns (internal design notes, CM triggers)."""

from app.core.pipelines.card_outcomes import trigger_change_lines


def _state(sig="a", key="", desc="on, cron '0 9 * * *' in UTC, input {}", kind="cron"):
    return {"p": "Ship", "t": kind, "s": sig, "k": key, "d": desc}


def test_no_change_no_lines():
    seen = {"t1": _state()}
    assert trigger_change_lines(seen, {"t1": _state()}) == []


def test_new_changed_deleted_and_new_key():
    seen = {"t1": _state(), "t2": _state(kind="webhook", key="b1", desc="on"), "t3": _state()}
    now = {
        "t1": _state(sig="b", desc="off, cron '0 9 * * *' in UTC, input {}"),
        "t2": _state(kind="webhook", key="b2", desc="on"),
        "t4": _state(desc="on, cron '0 12 * * 6' in UTC, input {}"),
    }
    lines = trigger_change_lines(seen, now)
    assert "- schedule t1 of pipeline 'Ship' changed, now: off, cron '0 9 * * *' in UTC, input {}." in lines
    assert "- webhook t2 of pipeline 'Ship' changed, now: on; its key was replaced." in lines
    assert "- new schedule t4 of pipeline 'Ship': on, cron '0 12 * * 6' in UTC, input {}." in lines
    assert "- schedule t3 of pipeline 'Ship' was deleted." in lines
    assert len(lines) == 4  # every trigger changed: no "unchanged" lines


def test_a_change_also_lists_the_unchanged_ones():
    seen = {"t1": _state(), "t2": _state(desc="off, cron '0 10 * * 1-5' in UTC, input {}")}
    now = {"t1": _state(sig="b", desc="off"), "t2": seen["t2"]}
    lines = trigger_change_lines(seen, now)
    assert lines == [
        "- schedule t1 of pipeline 'Ship' changed, now: off.",
        "- unchanged schedule t2 of pipeline 'Ship': off, cron '0 10 * * 1-5' in UTC, input {}.",
    ]
