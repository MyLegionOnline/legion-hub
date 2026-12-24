"""Webhook triggers of pipelines (internal design notes E9, R20).

A ``pipeline_trigger`` of type ``webhook`` starts a run when an outside
system POSTs to ``/api/v1/rooms/{room}/pipelines/{id}/webhook/{trigger}``.

* **Key.** The Hub generates it when the trigger is created and keeps it in
  the room's secret bindings (purpose ``pipeline_webhook``, ``secret_ref`` =
  the binding id); the person sees it once. ``auth = hmac`` (default) checks
  ``X-Legion-Signature-256`` or GitHub's ``X-Hub-Signature-256``
  (``sha256=<hex HMAC of the raw body>``); ``auth = token`` compares the key
  with ``X-Legion-Webhook-Token``, ``X-Gitlab-Token`` or
  ``Authorization: Bearer``.
* **Filter.** ``filters`` — conditions ``{path, op (eq|in|exists|regex),
  value}``, all must hold; a delivery that fails one is answered 202 and
  queues nothing.
* **Input.** ``input`` (static) plus ``input_map`` — run input field → path
  in the payload. The result is checked against the template's input schema
  like any run.
* **Duplicates.** ``idempotency_path`` names the delivery id (a payload path
  or a header): the run's ``idempotency_key`` is ``webhook:<trigger>:<id>``,
  a repeated delivery returns the run it made.
* **Limits.** Body ≤ 256 KB; at most ``max_runs_per_hour`` runs per trigger
  (default 30); at most 120 requests a minute per trigger before the key is
  even checked.

Paths: ``a.b.0.c`` walks the JSON payload (a number indexes a list), ``$`` is
the whole payload, ``$headers.<name>`` a request header (case-insensitive).
The payload is untrusted data: it reaches agents only through the Inputs
block of a node (core/pipelines/render.py), and never the room's chat.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets as pysecrets
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pipeline import TRIGGER_WEBHOOK, PipelineDef, PipelineRun, PipelineTrigger

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 256 * 1024
MAX_FILTERS = 20
MAX_INPUT_MAP = 30
MAX_IN_VALUES = 50
MAX_PATH_LEN = 200
MAX_PATH_SEGMENTS = 20
MAX_REGEX_LEN = 200
# A regex is matched against at most this much of a value.
MAX_REGEX_SUBJECT = 10_000
DEFAULT_MAX_RUNS_PER_HOUR = 30
MAX_RUNS_PER_HOUR = 120
REQUESTS_PER_MINUTE = 120
MAX_DELIVERY_ID_LEN = 150

AUTH_HMAC = "hmac"
AUTH_TOKEN = "token"
AUTH_MODES = (AUTH_HMAC, AUTH_TOKEN)
OPS = ("eq", "in", "exists", "regex")
WHOLE = "$"
HEADER_PREFIX = "$headers."

SIGNATURE_HEADERS = ("x-legion-signature-256", "x-hub-signature-256")
TOKEN_HEADERS = ("x-legion-webhook-token", "x-gitlab-token")

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_HEADER_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")

# Delivery results kept on the trigger for the UI.
RESULT_QUEUED = "queued"
RESULT_DUPLICATE = "duplicate"
RESULT_FILTERED = "filtered"
RESULT_DISABLED = "disabled"
RESULT_RATE_LIMITED = "rate_limited"
RESULT_INVALID_INPUT = "invalid_input"
RESULT_NO_DELIVERY_ID = "no_delivery_id"


class WebhookConfigError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def _path_error(path: Any, where: str, *, whole: bool = True) -> Optional[str]:
    if not isinstance(path, str) or not path.strip():
        return f"{where}: a path is required"
    path = path.strip()
    if len(path) > MAX_PATH_LEN:
        return f"{where}: the path is longer than {MAX_PATH_LEN} characters"
    if path == WHOLE:
        return None if whole else f"{where}: '$' (the whole payload) is not allowed here"
    if path.startswith(HEADER_PREFIX):
        if not _HEADER_RE.match(path[len(HEADER_PREFIX):]):
            return f"{where}: '{path}' is not a header name"
        return None
    if path.startswith("$"):
        return f"{where}: a path starts with a field name, '$' or '$headers.'"
    segments = path.split(".")
    if len(segments) > MAX_PATH_SEGMENTS or any(not s for s in segments):
        return f"{where}: '{path}' is not a path (fields joined by dots)"
    return None


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


PathCheck = Callable[[Any, str, bool], Optional[str]]


def _webhook_path_error(path: Any, where: str, whole: bool) -> Optional[str]:
    return _path_error(path, where, whole=whole)


def normalize_filters(raw: Any, errors: list[str], path_error: PathCheck = _webhook_path_error) -> list[dict]:
    """``filters`` of a trigger config; problems are appended to *errors*.

    Shared with the chain trigger (core/pipelines/chain.py), which checks
    its paths with its own *path_error*.
    """
    filters_out: list[dict] = []
    filters = raw or []
    if not isinstance(filters, list):
        errors.append("filters: a list of conditions")
        filters = []
    if len(filters) > MAX_FILTERS:
        errors.append(f"filters: at most {MAX_FILTERS} conditions")
    for i, cond in enumerate(filters[:MAX_FILTERS]):
        where = f"filters[{i}]"
        if not isinstance(cond, Mapping):
            errors.append(f"{where}: an object {{path, op, value}}")
            continue
        path = cond.get("path")
        err = path_error(path, where, False)
        if err:
            errors.append(err)
            continue
        op = cond.get("op") or "eq"
        value = cond.get("value")
        if op not in OPS:
            errors.append(f"{where}: op is one of {', '.join(OPS)}")
            continue
        if op == "eq" and not _scalar(value):
            errors.append(f"{where}: eq compares with a string, number, true/false or null")
            continue
        if op == "in":
            if not isinstance(value, list) or not value or len(value) > MAX_IN_VALUES \
                    or not all(_scalar(v) for v in value):
                errors.append(f"{where}: in takes a list of 1–{MAX_IN_VALUES} plain values")
                continue
        if op == "exists":
            value = True if value is None else value
            if not isinstance(value, bool):
                errors.append(f"{where}: exists takes true or false")
                continue
        if op == "regex":
            if not isinstance(value, str) or not value or len(value) > MAX_REGEX_LEN:
                errors.append(f"{where}: regex takes a pattern of 1–{MAX_REGEX_LEN} characters")
                continue
            try:
                re.compile(value)
            except re.error as exc:
                errors.append(f"{where}: the pattern does not compile ({exc})")
                continue
        filters_out.append({"path": path.strip(), "op": op, "value": value})
    return filters_out


def normalize_input_map(raw: Any, errors: list[str], path_error: PathCheck = _webhook_path_error,
                        *, source: str = "payload") -> dict[str, str]:
    """``input_map`` (run input field → path) of a trigger config."""
    input_map_out: dict[str, str] = {}
    input_map = raw or {}
    if not isinstance(input_map, Mapping):
        errors.append(f"input_map: an object, run input field → {source} path")
        input_map = {}
    if len(input_map) > MAX_INPUT_MAP:
        errors.append(f"input_map: at most {MAX_INPUT_MAP} fields")
    for key, path in list(input_map.items())[:MAX_INPUT_MAP]:
        if not isinstance(key, str) or not _KEY_RE.match(key):
            errors.append(f"input_map: '{key}' is not a field name")
            continue
        err = path_error(path, f"input_map.{key}", True)
        if err:
            errors.append(err)
            continue
        input_map_out[key] = path.strip()
    return input_map_out


def normalize_max_runs(raw: Any, errors: list[str], default: int = DEFAULT_MAX_RUNS_PER_HOUR) -> int:
    limit = default if raw is None else raw
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_RUNS_PER_HOUR:
        errors.append(f"max_runs_per_hour: a whole number from 1 to {MAX_RUNS_PER_HOUR}")
    return limit


def normalize_static_input(raw: Any, input_map: dict, errors: list[str]) -> Any:
    static_input = {} if raw is None else raw
    if input_map and not isinstance(static_input, Mapping):
        errors.append("input: must be an object when input_map adds fields to it")
    return static_input


def normalize_config(raw: Mapping[str, Any]) -> dict:
    """The webhook part of a trigger's ``config``; raises :class:`WebhookConfigError`."""
    errors: list[str] = []
    auth = raw.get("auth") or AUTH_HMAC
    if auth not in AUTH_MODES:
        errors.append(f"auth: one of {', '.join(AUTH_MODES)}")

    filters_out = normalize_filters(raw.get("filters"), errors)
    input_map_out = normalize_input_map(raw.get("input_map"), errors)

    idem = raw.get("idempotency_path")
    idem_out: Optional[str] = None
    if idem not in (None, ""):
        err = _path_error(idem, "idempotency_path", whole=False)
        if err:
            errors.append(err)
        else:
            idem_out = idem.strip()

    limit = normalize_max_runs(raw.get("max_runs_per_hour"), errors)
    static_input = normalize_static_input(raw.get("input"), input_map_out, errors)

    if errors:
        raise WebhookConfigError(errors)
    return {
        "auth": auth,
        "filters": filters_out,
        "input_map": input_map_out,
        "idempotency_path": idem_out,
        "max_runs_per_hour": limit,
        "input": static_input,
    }


def config_from(trigger: PipelineTrigger) -> dict:
    config = trigger.config or {}
    return {
        "auth": config.get("auth") or AUTH_HMAC,
        "filters": config.get("filters") or [],
        "input_map": config.get("input_map") or {},
        "idempotency_path": config.get("idempotency_path"),
        "max_runs_per_hour": config.get("max_runs_per_hour") or DEFAULT_MAX_RUNS_PER_HOUR,
        "input": config.get("input") if config.get("input") is not None else {},
    }


# ---------------------------------------------------------------------------
# payload
# ---------------------------------------------------------------------------


_MISSING = object()


def lookup(payload: Any, headers: Mapping[str, str], path: str) -> Any:
    """The value at *path*, or ``_MISSING``."""
    if path == WHOLE:
        return payload
    if path.startswith(HEADER_PREFIX):
        value = headers.get(path[len(HEADER_PREFIX):].lower())
        return _MISSING if value is None else value
    current = payload
    for segment in path.split("."):
        if isinstance(current, Mapping):
            if segment not in current:
                return _MISSING
            current = current[segment]
        elif isinstance(current, list) and segment.isdigit():
            index = int(segment)
            if index >= len(current):
                return _MISSING
            current = current[index]
        else:
            return _MISSING
    return current


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def _same(value: Any, expected: Any) -> bool:
    if not _scalar(value):
        return False
    if type(value) is type(expected) or (
        isinstance(value, (int, float)) and isinstance(expected, (int, float))
        and not isinstance(value, bool) and not isinstance(expected, bool)
    ):
        return value == expected
    # A header is always text: "1" matches 1, "true" matches true.
    return _text(value) == _text(expected)


def failed_filter(filters: list[dict], payload: Any, headers: Mapping[str, str]) -> Optional[str]:
    """``"<path> <op>"`` of the first condition that does not hold, or None."""
    for cond in filters:
        path, op, expected = cond["path"], cond["op"], cond.get("value")
        value = lookup(payload, headers, path)
        if op == "exists":
            ok = (value is not _MISSING and value is not None) == bool(expected)
        elif value is _MISSING:
            ok = False
        elif op == "eq":
            ok = _same(value, expected)
        elif op == "in":
            ok = any(_same(value, e) for e in expected or [])
        elif op == "regex":
            ok = _scalar(value) and value is not None and re.search(
                expected, _text(value)[:MAX_REGEX_SUBJECT]
            ) is not None
        else:  # pragma: no cover - normalize_config rejects it
            ok = False
        if not ok:
            return f"{path} {op}"
    return None


def build_input(config: dict, payload: Any, headers: Mapping[str, str]) -> Any:
    """The run input: the static input with the mapped payload fields set.

    A mapped path missing from the payload leaves its field unset; the
    template's input schema then decides whether the run can start.
    """
    static = config.get("input")
    input_map = config.get("input_map") or {}
    if not input_map:
        return {} if static is None else static
    out = dict(static or {})
    for key, path in input_map.items():
        value = lookup(payload, headers, path)
        if value is not _MISSING:
            out[key] = value
    return out


def delivery_id(config: dict, payload: Any, headers: Mapping[str, str]) -> tuple[bool, Optional[str]]:
    """``(configured, id)``; *id* is None when the path names nothing usable."""
    path = config.get("idempotency_path")
    if not path:
        return False, None
    value = lookup(payload, headers, path)
    if value is _MISSING or value is None or isinstance(value, bool) or not _scalar(value):
        return True, None
    text = _text(value).strip()
    if not text:
        return True, None
    if len(text) > MAX_DELIVERY_ID_LEN:
        text = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    return True, text


def idempotency_key(trigger_id: UUID, delivery: str) -> str:
    return f"webhook:{trigger_id}:{delivery}"


# ---------------------------------------------------------------------------
# authentication
# ---------------------------------------------------------------------------


def sign(secret: str, raw_body: bytes) -> str:
    """``sha256=<hex>`` — what a sender puts in ``X-Legion-Signature-256``."""
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def verify(auth: str, raw_body: bytes, headers: Mapping[str, str], secret: str) -> bool:
    """*headers* keys are lower case."""
    if not secret:
        return False
    if auth == AUTH_TOKEN:
        supplied = [headers.get(h, "").strip() for h in TOKEN_HEADERS]
        bearer = headers.get("authorization", "").strip()
        if bearer[:7].lower() == "bearer ":
            supplied.append(bearer[7:].strip())
        return any(s and hmac.compare_digest(s.encode(), secret.encode()) for s in supplied)
    expected = sign(secret, raw_body)
    for name in SIGNATURE_HEADERS:
        supplied = headers.get(name, "").strip()
        if supplied and hmac.compare_digest(supplied.encode(), expected.encode()):
            return True
    return False


class RequestLimiter:
    """Requests a minute per trigger, before the key is checked (per process)."""

    def __init__(self, per_minute: int = REQUESTS_PER_MINUTE):
        self.per_minute = per_minute
        self._hits: dict[UUID, deque] = {}

    def allow(self, trigger_id: UUID, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        hits = self._hits.setdefault(trigger_id, deque())
        while hits and hits[0] <= now - 60:
            hits.popleft()
        if len(hits) >= self.per_minute:
            return False
        hits.append(now)
        if len(self._hits) > 10_000:  # forget idle triggers
            for key in [k for k, v in self._hits.items() if not v or v[-1] <= now - 60]:
                self._hits.pop(key, None)
        return True


limiter = RequestLimiter()


# ---------------------------------------------------------------------------
# the key in the room's secret bindings
# ---------------------------------------------------------------------------


def new_secret() -> str:
    return "lwh_" + pysecrets.token_urlsafe(32)


async def create_secret(db: AsyncSession, *, room_id: UUID, owner_id: UUID, label: str,
                        request_id: Optional[UUID] = None,
                        source_ip: Optional[str] = None) -> tuple[str, str]:
    """Generate a key and bind it to the room; ``(binding id, key)``. Flushes only."""
    from app.core.secrets.crypto import SecretValue
    from app.core.secrets.runtime import service_for
    from app.core.secrets.store import BindingTarget
    from app.models.secret import SecretKind, SecretPurpose

    value = new_secret()
    service = service_for(db)
    meta = await service.create(
        owner_id=owner_id, kind=SecretKind.GIT_WEBHOOK_SECRET, label=label[:120],
        provider=None, value=SecretValue(value), request_id=request_id, source_ip=source_ip,
    )
    binding = await service.bind(
        owner_id=owner_id, secret_id=meta.id,
        target=BindingTarget(
            resource_type="room", resource_id=room_id,
            purpose=SecretPurpose.PIPELINE_WEBHOOK,
            expected_kind=SecretKind.GIT_WEBHOOK_SECRET,
        ),
        request_id=request_id, source_ip=source_ip,
    )
    return str(binding.id), value


async def _binding(db: AsyncSession, secret_ref: Optional[str]):
    from app.models.secret import SecretBinding, SecretPurpose

    if not secret_ref:
        return None
    try:
        binding_id = UUID(str(secret_ref))
    except ValueError:
        return None
    binding = await db.get(SecretBinding, binding_id)
    if binding is None:
        return None
    if str(getattr(binding.purpose, "value", binding.purpose)) != SecretPurpose.PIPELINE_WEBHOOK.value:
        return None
    return binding


async def drop_secret(db: AsyncSession, secret_ref: Optional[str]) -> None:
    """Delete the trigger's key (binding and the generated secret). Flushes only."""
    from app.core.secrets.runtime import service_for

    binding = await _binding(db, secret_ref)
    if binding is None:
        return
    try:
        await service_for(db).store.revoke_or_delete(
            owner_id=binding.owner_id, secret_id=binding.secret_id,
        )
    except Exception:
        logger.exception("pipelines: could not delete webhook key %s", secret_ref)
        await db.delete(binding)
        await db.flush()


async def drop_secrets_of_defs(db: AsyncSession, def_ids: Any) -> None:
    """Room deletion: the keys of every webhook trigger of these templates."""
    rows = (
        await db.execute(
            select(PipelineTrigger.secret_ref).where(
                PipelineTrigger.def_id.in_(def_ids),
                PipelineTrigger.type == TRIGGER_WEBHOOK,
                PipelineTrigger.secret_ref.is_not(None),
            )
        )
    ).scalars().all()
    for ref in rows:
        await drop_secret(db, ref)


async def resolve_secret(db: AsyncSession, trigger: PipelineTrigger, room_id: UUID, *,
                         request_id: Optional[UUID] = None,
                         source_ip: Optional[str] = None) -> Optional[str]:
    """The trigger's key, or None when it is gone or its owner left the room."""
    from app.core.secrets.runtime import resolve_for_use
    from app.models.secret import SecretPurpose, SecretResourceType

    binding = await _binding(db, trigger.secret_ref)
    if binding is None or binding.resource_id != room_id:
        return None
    try:
        value = await resolve_for_use(
            db=db, owner_id=binding.owner_id,
            resource_type=SecretResourceType.ROOM, resource_id=room_id,
            purpose=SecretPurpose.PIPELINE_WEBHOOK, binding_id=binding.id,
            request_id=request_id or uuid4(), source_ip=source_ip,
        )
    except Exception as exc:  # denied, unavailable, undecryptable
        logger.info("pipelines: webhook key of trigger %s not usable: %s", trigger.id, type(exc).__name__)
        return None
    return value.reveal()


# ---------------------------------------------------------------------------
# a delivery
# ---------------------------------------------------------------------------


def _record(trigger: PipelineTrigger, now: datetime, result: str, *,
            detail: Optional[str] = None, run_id: Optional[UUID] = None,
            window: Optional[dict] = None) -> None:
    cursor = dict(trigger.cursor or {})
    cursor["last_delivery"] = {
        "at": _iso(now), "result": result, "detail": detail,
        "run_id": str(run_id) if run_id else None,
    }
    if window is not None:
        cursor["window"] = window
    trigger.cursor = cursor
    trigger.updated_at = now


def _window(trigger: PipelineTrigger, now: datetime) -> dict:
    """Runs queued in the current hour-long window."""
    window = dict((trigger.cursor or {}).get("window") or {})
    try:
        start = datetime.fromisoformat(str(window.get("start")).replace("Z", "+00:00"))
    except ValueError:
        start = None
    if start is None or now - start >= timedelta(hours=1) or start > now:
        return {"start": _iso(now), "runs": 0}
    return {"start": window["start"], "runs": int(window.get("runs") or 0)}


def _retry_after(window: dict, now: datetime) -> int:
    start = datetime.fromisoformat(window["start"].replace("Z", "+00:00"))
    return max(1, int((start + timedelta(hours=1) - now).total_seconds()) + 1)


async def _existing_run(db: AsyncSession, def_id: UUID, key: str) -> Optional[PipelineRun]:
    return (
        await db.execute(
            select(PipelineRun).where(
                PipelineRun.def_id == def_id, PipelineRun.idempotency_key == key,
            )
        )
    ).scalars().first()


async def deliver(db: AsyncSession, pdef: PipelineDef, trigger_id: UUID, payload: Any,
                  headers: Mapping[str, str], now: Optional[datetime] = None) -> tuple[int, dict]:
    """Handle an authenticated delivery; ``(HTTP status, body)``.

    The trigger row stays locked until the run is queued, so deliveries of
    one trigger are counted and deduplicated one at a time.
    """
    from app.core.pipelines import runs as engine
    from app.core.pipelines.triggers import _report_failure
    from app.models.pipeline import TRIGGER_WEBHOOK as WEBHOOK

    now = now or _now()
    def_id = pdef.id  # read before any rollback can expire it
    trigger = (
        await db.execute(
            select(PipelineTrigger).where(PipelineTrigger.id == trigger_id)
            .with_for_update().execution_options(populate_existing=True)
        )
    ).scalars().first()
    if trigger is None:
        await db.rollback()
        return 404, {"detail": "Not found"}
    config = config_from(trigger)

    if not trigger.enabled:
        _record(trigger, now, RESULT_DISABLED)
        db.add(trigger)
        await db.commit()
        return 202, {"accepted": False, "reason": RESULT_DISABLED}

    failed = failed_filter(config["filters"], payload, headers)
    if failed is not None:
        _record(trigger, now, RESULT_FILTERED, detail=failed)
        db.add(trigger)
        await db.commit()
        return 202, {"accepted": False, "reason": RESULT_FILTERED, "condition": failed}

    configured, delivery = delivery_id(config, payload, headers)
    key: Optional[str] = None
    if configured:
        if delivery is None:
            _record(trigger, now, RESULT_NO_DELIVERY_ID, detail=config["idempotency_path"])
            db.add(trigger)
            await db.commit()
            return 422, {"accepted": False, "reason": RESULT_NO_DELIVERY_ID,
                         "detail": f"no delivery id at {config['idempotency_path']}"}
        key = idempotency_key(trigger.id, delivery)
        existing = await _existing_run(db, def_id, key)
        if existing is not None:
            _record(trigger, now, RESULT_DUPLICATE, run_id=existing.id)
            db.add(trigger)
            await db.commit()
            return 200, {"accepted": True, "created": False, "run_id": str(existing.id),
                         "status": existing.status}

    window = _window(trigger, now)
    if window["runs"] >= config["max_runs_per_hour"]:
        _record(trigger, now, RESULT_RATE_LIMITED, window=window)
        db.add(trigger)
        await db.commit()
        return 429, {"accepted": False, "reason": RESULT_RATE_LIMITED,
                     "retry_after": _retry_after(window, now)}

    run_input = build_input(config, payload, headers)
    window = {**window, "runs": window["runs"] + 1}
    _record(trigger, now, RESULT_QUEUED, window=window)
    db.add(trigger)
    previous_error = trigger.last_error
    trigger_payload = {"trigger_id": str(trigger.id), "received_at": _iso(now)}
    if delivery is not None:
        trigger_payload["delivery_id"] = delivery
    try:
        # create_run commits the trigger's counters with the run and only
        # then releases the row lock.
        run, created = await engine.create_run(
            pdef, db,
            run_input=run_input,
            trigger_type=WEBHOOK,
            created_by=trigger.created_by,
            idempotency_key=key,
            trigger_payload=trigger_payload,
        )
    except engine.RunInputError as exc:
        error = "; ".join(exc.errors)[:2000]
        window = {**window, "runs": window["runs"] - 1}
        _record(trigger, now, RESULT_INVALID_INPUT, window=window)
        trigger.last_error = error
        db.add(trigger)
        await db.commit()
        if error != previous_error:
            # The error may quote the payload: the chat gets no detail.
            await _report_failure(
                trigger, pdef, "the delivery did not fit the pipeline", db,
                content=(f'Webhook run of pipeline "{pdef.name}" did not start: the delivery '
                         "did not fit the pipeline's input or a role is not assigned. "
                         "See the trigger in the Pipelines tab."),
            )
        return 422, {"accepted": False, "reason": RESULT_INVALID_INPUT, "errors": exc.errors[:20]}
    except IntegrityError:
        # Defensive: the row lock serializes one trigger's deliveries, so the
        # unique (def_id, idempotency_key) should not fire; if it does, the
        # delivery is a duplicate.
        await db.rollback()
        existing = await _existing_run(db, def_id, key) if key else None
        if existing is None:
            raise
        return 200, {"accepted": True, "created": False, "run_id": str(existing.id),
                     "status": existing.status}

    trigger = await db.get(PipelineTrigger, trigger_id)
    if trigger is not None:
        trigger.last_run_id = run.id
        trigger.last_fired_at = now
        trigger.last_error = None
        _record(trigger, now, RESULT_QUEUED if created else RESULT_DUPLICATE, run_id=run.id)
        db.add(trigger)
        await db.commit()
    logger.info("pipelines: webhook trigger %s queued run %s", trigger_id, run.id)
    return 202, {"accepted": True, "created": created, "run_id": str(run.id), "status": run.status}


def webhook_out(trigger: PipelineTrigger, room_id: UUID) -> dict:
    config = config_from(trigger)
    return {
        "id": str(trigger.id),
        "pipeline_id": str(trigger.def_id),
        "type": trigger.type,
        "path": f"/api/v1/rooms/{room_id}/pipelines/{trigger.def_id}/webhook/{trigger.id}",
        "auth": config["auth"],
        "filters": config["filters"],
        "input_map": config["input_map"],
        "idempotency_path": config["idempotency_path"],
        "max_runs_per_hour": config["max_runs_per_hour"],
        "input": config["input"],
        "enabled": trigger.enabled,
        "has_secret": bool(trigger.secret_ref),
        "last_delivery": (trigger.cursor or {}).get("last_delivery"),
        "last_fired_at": trigger.last_fired_at,
        "last_run_id": str(trigger.last_run_id) if trigger.last_run_id else None,
        "last_error": trigger.last_error,
        "created_by": str(trigger.created_by) if trigger.created_by else None,
        "created_at": trigger.created_at,
        "updated_at": trigger.updated_at,
    }
