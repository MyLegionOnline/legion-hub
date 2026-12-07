"""Deploy settings a person writes into ``git_config`` (internal design notes E1).

Covers:
  * ``deploy_profile.validate_deploy_settings`` — types, the hook URL rules,
    ``deploy_mode`` values, ``deploy_notes`` length and secret-looking text;
  * the room schemas run it on create and update, and still refuse a
    plain-text ``deploy_hook_secret``;
  * the ``deploy_hook`` binding purpose (kind ``git_webhook_secret``, no
    injection config);
  * the legacy migration moves ``deploy_hook_secret`` into a binding;
  * the profile counts a bound key as a signed hook.
"""
from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core import deploy_profile
from app.core.secrets.migration import discover_legacy_sources
from app.core.secrets.store import BindingTarget, PostgresEncryptedSecretStore, SecretAccessDenied
from app.models.room import Room
from app.models.secret import SecretKind, SecretPurpose, SecretResourceType
from app.schemas.room import RoomUpdate

validate = deploy_profile.validate_deploy_settings


# ── validate_deploy_settings ────────────────────────────────────────────────

def test_untouched_keys_pass_through():
    cfg = {"repo_url": "https://github.com/o/r", "branch": "main"}
    assert validate(cfg) == cfg


@pytest.mark.parametrize("url", [
    "https://ci.example/hook",
    "https://api.vercel.com/v1/integrations/deploy/prj_x/abc?buildCache=false",
    "http://localhost:8080/hook",
    "http://127.0.0.1/hook",
    "http://deploy.localhost/hook",
])
def test_hook_url_accepted(url):
    assert validate({"deploy_hook_url": f"  {url} "})["deploy_hook_url"] == url


@pytest.mark.parametrize("url, fragment", [
    ("http://ci.example/hook", "https://"),
    ("ftp://ci.example/hook", "https://"),
    ("https://user:pw@ci.example/hook", "user name or password"),
    ("https:///nohost", "not a valid URL"),
    ("hook", "not a valid URL"),
    ("https://ci.example/" + "a" * 2100, "longer than"),
])
def test_hook_url_refused(url, fragment):
    with pytest.raises(ValueError, match=fragment):
        validate({"deploy_hook_url": url})


def test_empty_values_remove_the_key():
    out = validate({
        "deploy_hook_url": "  ",
        "deploy_notes": "",
        "deploy_hook_secret_binding_id": "",
        "deploy_mode": "AUTO",
    })
    assert out == {
        "deploy_hook_url": None,
        "deploy_notes": None,
        "deploy_hook_secret_binding_id": None,
        "deploy_mode": None,
    }


def test_none_removes_and_is_not_checked():
    cfg = {"deploy_hook_url": None, "deploy_push_main": None, "deploy_mode": None, "deploy_notes": None}
    assert validate(cfg) == cfg


def test_push_main_must_be_bool():
    assert validate({"deploy_push_main": True})["deploy_push_main"] is True
    with pytest.raises(ValueError, match="true or false"):
        validate({"deploy_push_main": "yes"})


def test_deploy_mode_values():
    assert validate({"deploy_mode": " External "})["deploy_mode"] == "external"
    with pytest.raises(ValueError, match="deploy_mode"):
        validate({"deploy_mode": "netlify"})


def test_binding_id_must_be_uuid():
    bid = str(uuid4())
    assert validate({"deploy_hook_secret_binding_id": bid})["deploy_hook_secret_binding_id"] == bid
    with pytest.raises(ValueError, match="binding id"):
        validate({"deploy_hook_secret_binding_id": "s3cr3t"})


def test_notes_length_and_secrets():
    ok = "Netlify builds `main` automatically after a push."
    assert validate({"deploy_notes": f" {ok} "})["deploy_notes"] == ok
    with pytest.raises(ValueError, match="longer than"):
        validate({"deploy_notes": "x" * (deploy_profile.DEPLOY_NOTES_MAX + 1)})
    with pytest.raises(ValueError, match="password or key"):
        validate({"deploy_notes": "ssh in, password: hunter2, then make deploy"})


# ── room schemas ────────────────────────────────────────────────────────────

def test_room_update_runs_the_checks():
    upd = RoomUpdate(git_config={"deploy_hook_url": "https://ci.example/h", "deploy_mode": "external"})
    assert upd.git_config["deploy_mode"] == "external"
    with pytest.raises(ValidationError, match="https://"):
        RoomUpdate(git_config={"deploy_hook_url": "http://ci.example/h"})


def test_room_update_still_refuses_plain_text_hook_secret():
    with pytest.raises(ValidationError, match="SecretStore binding"):
        RoomUpdate(git_config={"deploy_hook_secret": "s3cr3t"})


# ── binding purpose ─────────────────────────────────────────────────────────

def _target(**kw):
    base = dict(resource_type=SecretResourceType.ROOM, resource_id=uuid4(), purpose=SecretPurpose.DEPLOY_HOOK)
    base.update(kw)
    return BindingTarget(**base)


def test_deploy_hook_binding_takes_a_webhook_secret():
    target = PostgresEncryptedSecretStore._validate_target(_target(expected_kind=SecretKind.GIT_WEBHOOK_SECRET))
    assert target.purpose == SecretPurpose.DEPLOY_HOOK


@pytest.mark.parametrize("kw", [
    {"expected_kind": SecretKind.GIT_ACCESS_TOKEN},
    {"injection_config": {"env_name": "HOOK"}},
    {"resource_type": SecretResourceType.AGENT},
])
def test_deploy_hook_binding_refuses_other_shapes(kw):
    with pytest.raises(SecretAccessDenied):
        PostgresEncryptedSecretStore._validate_target(_target(**kw))


# ── legacy migration ────────────────────────────────────────────────────────

class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _Session:
    def __init__(self, *rows):
        self._rows = iter(rows)

    async def execute(self, _statement):
        return _Result(next(self._rows))


@pytest.mark.asyncio
async def test_migration_moves_plain_text_hook_secret_into_a_binding():
    room = Room(
        id=uuid4(), creator_id=uuid4(), name="R",
        git_config={"deploy_hook_url": "https://ci.example/h", "deploy_hook_secret": "hook-key"},
    )
    candidates, issues = await discover_legacy_sources(_Session([], [room], []))

    assert issues == []
    (candidate,) = candidates
    assert candidate.json_path == "git_config.deploy_hook_secret"
    assert candidate.purpose == SecretPurpose.DEPLOY_HOOK
    assert candidate.kind == SecretKind.GIT_WEBHOOK_SECRET
    assert "hook-key" not in repr(candidate)

    binding_id = uuid4()
    rewritten = candidate.rewritten_config(binding_id)
    assert "deploy_hook_secret" not in rewritten
    assert rewritten["deploy_hook_secret_binding_id"] == str(binding_id)
    assert rewritten["deploy_hook_url"] == "https://ci.example/h"


# ── profile ─────────────────────────────────────────────────────────────────

def test_profile_counts_a_bound_key_as_signed():
    facts = deploy_profile.facts_from_git_config({
        "deploy_hook_url": "https://ci.example/h",
        "deploy_hook_secret_binding_id": str(uuid4()),
    })
    assert facts["hook_url"] is True and facts["hook_signed"] is True


def test_masked_hook_url_is_refused():
    """E2 — the API shows ``scheme://host/…``; sent back, it must not replace the real hook."""
    with pytest.raises(ValueError, match="masked"):
        validate({"deploy_hook_url": "https://api.vercel.com/…"})


def test_room_response_masks_the_hook_url():
    from app.schemas.room import RoomOut

    out = RoomOut.sanitize_legacy_config({
        "repo_url": "https://github.com/o/r",
        "deploy_hook_url": "https://api.render.com/deploy/srv-abc?key=xyz",
    })
    assert out["deploy_hook_url"] == "https://api.render.com/…"
    assert out["repo_url"] == "https://github.com/o/r"


# ── E5 findings 2 and 3 ─────────────────────────────────────────────────────

def test_unticked_push_main_removes_the_key():
    assert validate({"deploy_push_main": False})["deploy_push_main"] is None
    assert RoomUpdate(git_config={"deploy_push_main": False}).git_config["deploy_push_main"] is None


def test_refused_git_config_is_not_echoed_back():
    """A 422 on git_config must not carry the hook URL or the notes back as ``input``."""
    from fastapi.testclient import TestClient

    from app.api import deps
    from app.main import app

    hook = "http://hooks.example.com/abc/SECRETPATH"
    app.dependency_overrides[deps.get_current_user] = lambda: None
    try:
        res = TestClient(app).put(f"/api/v1/rooms/{uuid4()}", json={"git_config": {"deploy_hook_url": hook}})
    finally:
        app.dependency_overrides.pop(deps.get_current_user, None)
    assert res.status_code == 422
    assert "SECRETPATH" not in res.text
    assert "https://" in res.json()["detail"][0]["msg"]
