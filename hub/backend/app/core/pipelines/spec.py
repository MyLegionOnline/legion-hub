"""Validator of a pipeline template ``spec`` (internal design notes E3).

One validator for both paths that write templates — the Pipelines tab form and
ChatMaster's tools (R14). It never raises on bad input: :func:`validate_spec`
returns every problem it finds as ``"<path>: <message>"`` lines
(``nodes[2].prompt: unknown reference nodes.wirte``) plus warnings that do not
block a save (R23: Inputs may outgrow ``inputs_token_limit``).

Shape (see the plan for the full example)::

    {"input_schema": {...JSON Schema of the run input...},
     "roles": {"writer": {"description": "..."}},
     "settings": {"final_review": true, "run_timeout_min": 480, ...},
     "nodes": [
        {"key": "structure", "type": "agent", "role": "writer", "prompt": "...",
         "output_schema": {...}, "retries": 1, "timeout_min": 60},
        {"key": "article", "type": "group", "for_each": "nodes.structure.output.topics",
         "max_items": 20, "depends_on": ["structure"], "nodes": [...]},
        {"key": "approve", "type": "approval", "depends_on": ["article"], "prompt": "..."}]}

References in a prompt (``{{ expr }}``):

* ``input`` / ``input.a.b`` — the run input;
* ``item`` / ``item.a`` / ``item_index`` — the copy's element, inside a group;
* ``nodes.k.output`` / ``nodes.k.output.a`` — an upstream agent node's output
  (inside a group a sibling means the same copy);
* ``nodes.g`` — the outputs of every copy of group ``g`` (a JSON list);
  ``nodes.g[*].output.a`` — one field of each; ``count(nodes.g)`` — how many.

A group's *output* is the output of its one sink node (the child no sibling
depends on), or of the child named by its ``output`` field.

A node's ``when`` (internal design notes) is a
condition without braces over the same references; the node runs only when it
holds::

    when := ("not")* operand (("==" | "!=") literal)?
    operand := reference | count(nodes.g)
    literal := a JSON scalar: "text", 3, 1.5, true, false, null

A reference alone is tested for truthiness (``false``, ``null``, ``0``, ``""``,
``[]``, ``{}`` are false); a missing field is ``null``. A node mentioned in
``when`` becomes a dependency, as a ``for_each`` source does.
"""

from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

NODE_AGENT = "agent"
NODE_APPROVAL = "approval"
NODE_GROUP = "group"
NODE_TYPES = (NODE_AGENT, NODE_APPROVAL, NODE_GROUP)

JOIN_ALL = "all"
JOIN_ANY_SUCCESS = "any_success"
JOINS = (JOIN_ALL, JOIN_ANY_SUCCESS)

ON_TIMEOUT_CONTINUE = "continue"
ON_TIMEOUT_CANCEL = "cancel"

MAX_GROUP_ITEMS = 20          # R3: a group never has more than 20 copies
MAX_NODES = 60                # every node, group children included
MAX_RETRIES = 5
MAX_PROMPT_CHARS = 20_000
MAX_TITLE_CHARS = 200
MAX_WHEN_CHARS = 500
MAX_TIMEOUT_MIN = 7 * 24 * 60

DEFAULT_SETTINGS: dict[str, Any] = {
    "final_review": True,
    "run_timeout_min": 480,
    "max_cost_usd": None,
    "inputs_token_limit": 30_000,
    "release_queue_while_waiting": False,
}

KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
RESERVED_KEYS = frozenset({"input", "item", "item_index", "nodes", "count"})
REF_RE = re.compile(r"\{\{\s*(.*?)\s*\}\}", re.S)
_SEG = r"[A-Za-z_][A-Za-z0-9_\-]*"
_PATH_RE = re.compile(rf"^{_SEG}(?:\.{_SEG})*$")
_PROJECTION_RE = re.compile(rf"^nodes\.({_SEG})\[\*\]\.output((?:\.{_SEG})*)$")
_COUNT_RE = re.compile(rf"^count\(\s*nodes\.({_SEG})\s*\)$")

# Size guesses (characters) for values a schema does not bound.
_UNBOUNDED_CHARS = 2_000
_STRING_CHARS = 1_000
_ARRAY_ITEMS = 10
_OUTPUT_CAP_CHARS = 64 * 1024


class _Any:
    """A schema the validator cannot see into (no ``properties``, ``anyOf`` …)."""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "ANY"


ANY = _Any()


@dataclass
class Ref:
    """One parsed ``{{ expr }}`` reference."""

    expr: str
    kind: str                     # input | item | item_index | node | group | projection | count
    key: Optional[str] = None     # node / group key
    path: tuple[str, ...] = ()    # inside input / item / output


@dataclass
class ValidationResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # The spec with defaults filled in and implicit for_each dependencies
    # added; None when there are errors.
    spec: Optional[dict] = None

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_dict(self) -> dict:
        return {"ok": self.ok, "errors": list(self.errors), "warnings": list(self.warnings)}


class SpecError(ValueError):
    """Raised by :func:`require_valid` with the validator's error list."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors[:5]))


# ---------------------------------------------------------------------------
# References
# ---------------------------------------------------------------------------


def parse_ref(expr: str) -> Ref | str:
    """Parse one reference expression; a string return is the error text."""
    expr = expr.strip()
    m = _COUNT_RE.match(expr)
    if m:
        return Ref(expr, "count", key=m.group(1))
    m = _PROJECTION_RE.match(expr)
    if m:
        path = tuple(p for p in m.group(2).split(".") if p)
        return Ref(expr, "projection", key=m.group(1), path=path)
    if not _PATH_RE.match(expr):
        return f"malformed reference {{{{{expr}}}}}"
    parts = expr.split(".")
    head = parts[0]
    if head == "input":
        return Ref(expr, "input", path=tuple(parts[1:]))
    if head == "item":
        return Ref(expr, "item", path=tuple(parts[1:]))
    if head == "item_index":
        if len(parts) > 1:
            return f"item_index has no fields: {expr}"
        return Ref(expr, "item_index")
    if head == "nodes":
        if len(parts) < 2:
            return f"incomplete reference {expr}"
        key = parts[1]
        if len(parts) == 2:
            return Ref(expr, "group", key=key)
        if parts[2] != "output":
            return f"unknown reference {expr} (expected nodes.{key}.output…)"
        return Ref(expr, "node", key=key, path=tuple(parts[3:]))
    return f"unknown reference {expr}"


def iter_refs(text: str) -> Iterable[tuple[str, Ref | str]]:
    """Yield ``(raw_expr, parsed)`` for every ``{{…}}`` in *text*."""
    for m in REF_RE.finditer(text or ""):
        yield m.group(1), parse_ref(m.group(1))


# ---------------------------------------------------------------------------
# Conditions (``when``)
# ---------------------------------------------------------------------------

_NOT_RE = re.compile(r"^not\s+")
_WHEN_RE = re.compile(
    r"^(count\(\s*[^()\s]+\s*\)|[A-Za-z0-9_.\-\[\]*]+)\s*(?:(==|!=)\s*(.*?))?\s*$", re.S,
)


@dataclass(frozen=True)
class WhenExpr:
    """A parsed ``when`` condition."""

    text: str
    negate: bool                  # an odd number of leading ``not``
    ref: Ref
    op: Optional[str] = None      # "==" | "!=" | None (truthiness)
    literal: Any = None


def parse_when(text: Any) -> WhenExpr | str:
    """Parse a ``when`` condition; a string return is the error text."""
    if not isinstance(text, str) or not text.strip():
        return "must be a non-empty condition, e.g. nodes.check.output.ok"
    rest = text.strip()
    if "{{" in rest or "}}" in rest:
        return "write the condition without {{ }}, e.g. nodes.check.output.ok"
    negate = False
    while True:
        m = _NOT_RE.match(rest)
        if not m:
            break
        negate = not negate
        rest = rest[m.end():].lstrip()
    m = _WHEN_RE.match(rest)
    if not m:
        return (f"cannot read condition {text.strip()!r}: expected [not] <reference> "
                "[== or != <JSON value>] (and / or are not supported)")
    ref = parse_ref(m.group(1))
    if isinstance(ref, str):
        return ref
    op = m.group(2)
    literal: Any = None
    if op is not None:
        raw = m.group(3) or ""
        try:
            literal = json.loads(raw)
        except ValueError:
            return (f"{raw!r} is not a JSON value: write text in double quotes (\"down\"), "
                    "numbers, true, false or null")
        if isinstance(literal, (list, dict)):
            return "compare with a single value (text, number, true, false or null)"
        if isinstance(literal, float) and not math.isfinite(literal):
            return f"{raw!r} is not a finite number"
    return WhenExpr(text.strip(), negate, ref, op, literal)


def json_truthy(value: Any) -> bool:
    """JSON truthiness: false, null, 0, "", [] and {} are false."""
    return bool(value)


def json_equal(a: Any, b: Any) -> bool:
    """Equality without Python's ``True == 1``: booleans equal only booleans."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    return a == b


def eval_when(expr: WhenExpr, resolve: Callable[[Ref], Any]) -> bool:
    """Evaluate *expr*; ``resolve`` returns a reference's value (None if missing)."""
    value = resolve(expr.ref)
    if expr.op is None:
        result = json_truthy(value)
    else:
        result = json_equal(value, expr.literal)
        if expr.op == "!=":
            result = not result
    return not result if expr.negate else result


# ---------------------------------------------------------------------------
# JSON-Schema helpers
# ---------------------------------------------------------------------------


def _types(schema: Any) -> set[str]:
    if not isinstance(schema, dict):
        return set()
    t = schema.get("type")
    if isinstance(t, str):
        return {t}
    if isinstance(t, list):
        return {x for x in t if isinstance(x, str)}
    return set()


def resolve_path(schema: Any, path: Iterable[str]) -> Any:
    """Follow *path* through object ``properties``.

    Returns the sub-schema, :data:`ANY` when the schema does not describe that
    level (free-form object, combinators), or None when the path names a field
    the schema rules out (declared ``properties`` without it — a typo).
    """
    current: Any = schema
    for seg in path:
        if current is ANY or not isinstance(current, dict) or not current:
            return ANY
        props = current.get("properties")
        if isinstance(props, dict) and props:
            if seg in props:
                current = props[seg]
                continue
            extra = current.get("additionalProperties")
            if isinstance(extra, dict):
                current = extra
                continue
            if extra is True:
                return ANY
            return None
        extra = current.get("additionalProperties")
        if extra is False:
            return None
        if isinstance(extra, dict):
            current = extra
            continue
        return ANY
    return current


def is_array_schema(schema: Any) -> bool:
    return isinstance(schema, dict) and "array" in _types(schema)


def array_items_schema(schema: Any) -> Any:
    items = schema.get("items") if isinstance(schema, dict) else None
    return items if isinstance(items, dict) and items else ANY


def estimate_chars(schema: Any, depth: int = 0) -> int:
    """Rough upper size of a JSON value of *schema*, in characters."""
    if schema is ANY or not isinstance(schema, dict) or not schema or depth > 8:
        return _UNBOUNDED_CHARS
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return max(len(str(v)) + 2 for v in enum)
    types = _types(schema)
    if "array" in types:
        n = schema.get("maxItems")
        n = n if isinstance(n, int) and n >= 0 else _ARRAY_ITEMS
        return min(_OUTPUT_CAP_CHARS, 2 + n * (estimate_chars(array_items_schema(schema), depth + 1) + 1))
    if "object" in types or "properties" in schema:
        props = schema.get("properties")
        if not isinstance(props, dict) or not props:
            return _UNBOUNDED_CHARS
        total = 2 + sum(len(k) + 4 + estimate_chars(v, depth + 1) for k, v in props.items())
        return min(_OUTPUT_CAP_CHARS, total)
    if "string" in types:
        n = schema.get("maxLength")
        return (n if isinstance(n, int) and n >= 0 else _STRING_CHARS) + 2
    if types & {"number", "integer"}:
        return 20
    if "boolean" in types:
        return 5
    if "null" in types:
        return 4
    return _UNBOUNDED_CHARS


def chars_to_tokens(chars: int) -> int:
    # Same margin as context_baseline.estimate_tokens (bytes / 4 × 1.2).
    return int(math.ceil(chars / 4 * 1.2))


def _check_json_schema(schema: Any) -> str | None:
    if not isinstance(schema, dict):
        return "must be a JSON Schema object"
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError
    except ImportError:  # pragma: no cover - jsonschema is a requirement
        return None
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        return f"invalid JSON Schema: {exc.message}"
    return None


# ---------------------------------------------------------------------------
# Graph helpers
# ---------------------------------------------------------------------------


def _ancestors(deps: dict[str, list[str]], key: str) -> set[str]:
    seen: set[str] = set()
    stack = list(deps.get(key, ()))
    while stack:
        k = stack.pop()
        if k in seen:
            continue
        seen.add(k)
        stack.extend(deps.get(k, ()))
    return seen


def _find_cycle(deps: dict[str, list[str]]) -> list[str] | None:
    """Return one cycle as a key list, or None."""
    WHITE, GREY, BLACK = 0, 1, 2
    color = {k: WHITE for k in deps}
    path: list[str] = []

    def visit(k: str) -> list[str] | None:
        color[k] = GREY
        path.append(k)
        for d in deps.get(k, ()):
            if d not in color:
                continue
            if color[d] == GREY:
                return path[path.index(d):] + [d]
            if color[d] == WHITE:
                found = visit(d)
                if found:
                    return found
        path.pop()
        color[k] = BLACK
        return None

    for k in list(deps):
        if color[k] == WHITE:
            found = visit(k)
            if found:
                return found
    return None


def topo_order(deps: dict[str, list[str]]) -> list[str]:
    """Keys in an order where every key follows its dependencies (acyclic input)."""
    out: list[str] = []
    seen: set[str] = set()

    def visit(k: str) -> None:
        if k in seen:
            return
        seen.add(k)
        for d in deps.get(k, ()):
            if d in deps:
                visit(d)
        out.append(k)

    for k in deps:
        visit(k)
    return out


def group_sink(group: dict) -> Optional[str]:
    """The child whose output is the group's output, or None if ambiguous."""
    children = [c for c in group.get("nodes") or [] if isinstance(c, dict)]
    explicit = group.get("output")
    if isinstance(explicit, str) and explicit:
        return explicit if any(c.get("key") == explicit for c in children) else None
    depended = {d for c in children for d in (c.get("depends_on") or [])}
    sinks = [c.get("key") for c in children if c.get("key") not in depended]
    return sinks[0] if len(sinks) == 1 else None


def for_each_source(expr: str) -> tuple[str, Optional[str], tuple[str, ...]] | None:
    """``input.a.b`` → ("input", None, (a, b)); ``nodes.k.output.a`` → ("node", k, (a,))."""
    parsed = parse_ref(expr) if isinstance(expr, str) else None
    if isinstance(parsed, Ref):
        if parsed.kind == "input" and parsed.path:
            return "input", None, parsed.path
        if parsed.kind == "node":
            return "node", parsed.key, parsed.path
    return None


# ---------------------------------------------------------------------------
# The validator
# ---------------------------------------------------------------------------


class _Validator:
    def __init__(self, spec: Any) -> None:
        self.raw = spec
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def err(self, path: str, msg: str) -> None:
        self.errors.append(f"{path}: {msg}" if path else msg)

    def warn(self, path: str, msg: str) -> None:
        self.warnings.append(f"{path}: {msg}" if path else msg)

    # -- top level ---------------------------------------------------------

    def run(self) -> ValidationResult:
        spec = self.raw
        if not isinstance(spec, dict):
            self.err("", "spec must be a JSON object")
            return ValidationResult(self.errors, self.warnings)
        unknown = set(spec) - {"input_schema", "roles", "settings", "nodes", "description"}
        for k in sorted(unknown):
            self.err(k, "unknown field")

        out = copy.deepcopy(spec)
        input_schema = out.get("input_schema")
        if input_schema is None:
            input_schema = {"type": "object"}
            out["input_schema"] = input_schema
        problem = _check_json_schema(input_schema)
        if problem:
            self.err("input_schema", problem)
        elif "object" not in _types(input_schema) and "properties" not in input_schema:
            self.err("input_schema", 'the run input must be an object ("type": "object")')
        self.input_schema = input_schema if not problem else ANY

        roles = out.get("roles")
        if roles is None:
            roles = {}
            out["roles"] = roles
        if not isinstance(roles, dict):
            self.err("roles", "must be an object of role → {description}")
            roles = {}
        for rk, rv in roles.items():
            if not isinstance(rk, str) or not KEY_RE.match(rk):
                self.err(f"roles.{rk}", "role keys are lowercase letters, digits and _ (≤ 40)")
            if rv is not None and not isinstance(rv, dict):
                self.err(f"roles.{rk}", "must be an object (e.g. {\"description\": \"...\"})")
        self.roles = set(roles)
        self.used_roles: set[str] = set()

        out["settings"] = self._settings(out.get("settings"))
        self.settings = out["settings"]

        nodes = out.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            self.err("nodes", "at least one node is required")
            return ValidationResult(self.errors, self.warnings)
        self._nodes(nodes)

        for r in sorted(self.roles - self.used_roles):
            self.warn(f"roles.{r}", "role is declared but no node uses it")
        if self.errors:
            return ValidationResult(self.errors, self.warnings)
        return ValidationResult(self.errors, self.warnings, out)

    def _settings(self, raw: Any) -> dict:
        settings = dict(DEFAULT_SETTINGS)
        if raw is None:
            return settings
        if not isinstance(raw, dict):
            self.err("settings", "must be an object")
            return settings
        for k, v in raw.items():
            path = f"settings.{k}"
            if k not in DEFAULT_SETTINGS:
                self.err(path, "unknown setting")
                continue
            if k in ("final_review", "release_queue_while_waiting"):
                if not isinstance(v, bool):
                    self.err(path, "must be true or false")
                    continue
            elif k == "run_timeout_min":
                if v is not None and (not _is_int(v) or not 1 <= v <= MAX_TIMEOUT_MIN):
                    self.err(path, f"must be minutes between 1 and {MAX_TIMEOUT_MIN}, or null")
                    continue
            elif k == "max_cost_usd":
                if v is not None and (not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0):
                    self.err(path, "must be a positive number or null")
                    continue
            elif k == "inputs_token_limit":
                if not _is_int(v) or not 1_000 <= v <= 200_000:
                    self.err(path, "must be an integer between 1000 and 200000")
                    continue
            settings[k] = v
        return settings

    # -- nodes ---------------------------------------------------------------

    def _nodes(self, nodes: list) -> None:
        # Pass 1: shape and keys.
        self.top: dict[str, dict] = {}
        self.top_path: dict[str, str] = {}
        self.child_group: dict[str, str] = {}      # child key → group key
        self.children: dict[str, dict[str, dict]] = {}
        self.child_path: dict[str, str] = {}
        seen: set[str] = set()
        count = 0
        for i, node in enumerate(nodes):
            path = f"nodes[{i}]"
            if not isinstance(node, dict):
                self.err(path, "must be an object")
                continue
            count += 1
            key = self._node_shape(node, path, in_group=False, seen=seen)
            if key is None:
                continue
            self.top[key] = node
            self.top_path[key] = path
            if node.get("type") == NODE_GROUP:
                kids: dict[str, dict] = {}
                sub = node.get("nodes")
                if not isinstance(sub, list) or not sub:
                    self.err(f"{path}.nodes", "a group needs at least one node")
                    sub = []
                for j, child in enumerate(sub):
                    cpath = f"{path}.nodes[{j}]"
                    if not isinstance(child, dict):
                        self.err(cpath, "must be an object")
                        continue
                    count += 1
                    ckey = self._node_shape(child, cpath, in_group=True, seen=seen)
                    if ckey is None:
                        continue
                    kids[ckey] = child
                    self.child_group[ckey] = key
                    self.child_path[ckey] = cpath
                self.children[key] = kids
        if count > MAX_NODES:
            self.err("nodes", f"too many nodes ({count}); at most {MAX_NODES}")
        if self.errors:
            return

        # Pass 2: dependencies.
        self.deps: dict[str, list[str]] = {}
        for key, node in self.top.items():
            path = self.top_path[key]
            deps = self._dep_list(node, path)
            for d in deps:
                if d == key:
                    self.err(f"{path}.depends_on", "a node cannot depend on itself")
                elif d in self.child_group:
                    self.err(
                        f"{path}.depends_on",
                        f"{d} is inside group {self.child_group[d]}; depend on the group instead",
                    )
                elif d not in self.top:
                    self.err(f"{path}.depends_on", f"unknown node {d}")
            if node.get("type") == NODE_GROUP:
                self._group_for_each(key, node, path, deps)
            self._when_deps(node, key, deps, self.top)
            node["depends_on"] = deps
            self.deps[key] = [d for d in deps if d in self.top and d != key]
        self.child_deps: dict[str, dict[str, list[str]]] = {}
        for gkey, kids in self.children.items():
            cdeps: dict[str, list[str]] = {}
            for ckey, child in kids.items():
                cpath = self.child_path[ckey]
                deps = self._dep_list(child, cpath)
                for d in deps:
                    if d == ckey:
                        self.err(f"{cpath}.depends_on", "a node cannot depend on itself")
                    elif d not in kids:
                        self.err(
                            f"{cpath}.depends_on",
                            f"{d} is not a node of group {gkey} (a group node depends only "
                            "on nodes of the same group; the group itself depends on the rest)",
                        )
                self._when_deps(child, ckey, deps, kids)
                child["depends_on"] = deps
                cdeps[ckey] = [d for d in deps if d in kids and d != ckey]
            self.child_deps[gkey] = cdeps
            cycle = _find_cycle(cdeps)
            if cycle:
                self.err(f"{self.top_path[gkey]}.nodes", "dependency cycle: " + " → ".join(cycle))
            if gkey in self.top and self.top[gkey].get("output") is not None:
                out_key = self.top[gkey]["output"]
                if not isinstance(out_key, str) or out_key not in kids:
                    self.err(f"{self.top_path[gkey]}.output", f"unknown node {out_key} in this group")
        cycle = _find_cycle(self.deps)
        if cycle:
            self.err("nodes", "dependency cycle: " + " → ".join(cycle))
        if self.errors:
            return

        # Pass 3: prompts, conditions and references.
        for key, node in self.top.items():
            self._when(node, self.top_path[key], key, group=None)
            if node.get("type") == NODE_GROUP:
                for ckey, child in self.children[key].items():
                    self._when(child, self.child_path[ckey], ckey, group=key)
                    self._prompt(child, self.child_path[ckey], ckey, group=key)
            else:
                self._prompt(node, self.top_path[key], key, group=None)

    def _node_shape(self, node: dict, path: str, *, in_group: bool, seen: set[str]) -> str | None:
        key = node.get("key")
        ntype = node.get("type")
        ok = True
        if not isinstance(key, str) or not KEY_RE.match(key):
            self.err(f"{path}.key", "required; lowercase letters, digits and _ (≤ 40), starting with a letter")
            ok = False
        elif key in RESERVED_KEYS:
            self.err(f"{path}.key", f"{key} is reserved")
            ok = False
        elif key in seen:
            self.err(f"{path}.key", f"duplicate key {key}")
            ok = False
        else:
            seen.add(key)
        if ntype not in NODE_TYPES:
            self.err(f"{path}.type", f"must be one of {', '.join(NODE_TYPES)}")
            return None
        if in_group and ntype == NODE_GROUP:
            self.err(f"{path}.type", "groups cannot be nested")
            return None

        allowed = {"key", "type", "title", "depends_on", "join", "when"}
        if ntype == NODE_AGENT:
            allowed |= {"role", "prompt", "output_schema", "retries", "timeout_min"}
        elif ntype == NODE_APPROVAL:
            allowed |= {"prompt", "timeout_min", "on_timeout"}
        else:
            allowed |= {"for_each", "max_items", "nodes", "output"}
        for extra in sorted(set(node) - allowed):
            self.err(f"{path}.{extra}", f"unknown field for a {ntype} node")

        title = node.get("title")
        if title is not None and (not isinstance(title, str) or len(title) > MAX_TITLE_CHARS):
            self.err(f"{path}.title", f"must be text up to {MAX_TITLE_CHARS} characters")
        join = node.setdefault("join", JOIN_ALL)
        if join not in JOINS:
            self.err(f"{path}.join", f"must be one of {', '.join(JOINS)}")
        if "when" in node:
            when = node["when"]
            if when is None or (isinstance(when, str) and not when.strip()):
                node.pop("when")  # an empty condition = no condition
            elif isinstance(when, str) and len(when) > MAX_WHEN_CHARS:
                self.err(f"{path}.when", f"too long ({len(when)} > {MAX_WHEN_CHARS} characters)")
            else:
                parsed = parse_when(when)
                if isinstance(parsed, str):
                    self.err(f"{path}.when", parsed)
                else:
                    node["when"] = parsed.text

        if ntype in (NODE_AGENT, NODE_APPROVAL):
            prompt = node.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                self.err(f"{path}.prompt", "required")
            elif len(prompt) > MAX_PROMPT_CHARS:
                self.err(f"{path}.prompt", f"too long ({len(prompt)} > {MAX_PROMPT_CHARS} characters)")
            tm = node.get("timeout_min")
            if tm is not None and (not _is_int(tm) or not 1 <= tm <= MAX_TIMEOUT_MIN):
                self.err(f"{path}.timeout_min", f"must be minutes between 1 and {MAX_TIMEOUT_MIN}")
        if ntype == NODE_AGENT:
            role = node.get("role")
            if not isinstance(role, str) or not role:
                self.err(f"{path}.role", "required")
            elif role not in self.roles:
                self.err(f"{path}.role", f"role {role} is not declared in roles")
            else:
                self.used_roles.add(role)
            schema = node.get("output_schema")
            if schema is not None:
                problem = _check_json_schema(schema)
                if problem:
                    self.err(f"{path}.output_schema", problem)
            retries = node.setdefault("retries", 0)
            if not _is_int(retries) or not 0 <= retries <= MAX_RETRIES:
                self.err(f"{path}.retries", f"must be an integer between 0 and {MAX_RETRIES}")
        elif ntype == NODE_APPROVAL:
            on_timeout = node.get("on_timeout")
            if node.get("timeout_min") is not None:
                if on_timeout not in (ON_TIMEOUT_CONTINUE, ON_TIMEOUT_CANCEL):
                    self.err(
                        f"{path}.on_timeout",
                        "required with timeout_min: continue or cancel (R21 — no implicit action)",
                    )
            elif on_timeout is not None:
                self.err(f"{path}.on_timeout", "only meaningful together with timeout_min")
        elif ntype == NODE_GROUP:
            mi = node.setdefault("max_items", MAX_GROUP_ITEMS)
            if not _is_int(mi) or not 1 <= mi <= MAX_GROUP_ITEMS:
                self.err(f"{path}.max_items", f"must be between 1 and {MAX_GROUP_ITEMS}")
            if not isinstance(node.get("for_each"), str) or not node.get("for_each"):
                self.err(f"{path}.for_each", "required: input.<array> or nodes.<key>.output.<array>")
        return key if ok else None

    def _dep_list(self, node: dict, path: str) -> list[str]:
        deps = node.get("depends_on")
        if deps is None:
            return []
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            self.err(f"{path}.depends_on", "must be a list of node keys")
            return []
        return list(dict.fromkeys(deps))

    def _group_for_each(self, key: str, node: dict, path: str, deps: list[str]) -> None:
        expr = node.get("for_each")
        src = for_each_source(expr)
        if src is None:
            self.err(f"{path}.for_each", f"{expr!r} must be input.<array> or nodes.<key>.output.<array>")
            return
        kind, skey, spath = src
        if kind == "input":
            schema = resolve_path(self.input_schema, spath)
            where = "input_schema"
        else:
            src_node = self.top.get(skey or "")
            if src_node is None:
                if skey in self.child_group:
                    self.err(f"{path}.for_each", f"{skey} is inside a group; for_each needs a node outside groups")
                else:
                    self.err(f"{path}.for_each", f"unknown node {skey}")
                return
            if src_node.get("type") != NODE_AGENT:
                self.err(f"{path}.for_each", f"{skey} is not an agent node; only agent nodes have an output")
                return
            if src_node.get("output_schema") is None:
                self.err(f"{path}.for_each", f"{skey} has no output_schema to take the list from")
                return
            schema = resolve_path(src_node["output_schema"], spath)
            where = f"{skey}.output_schema"
            # The group waits for its source; add the edge if the author did not.
            if skey not in deps:
                deps.append(skey)
        if schema is None:
            self.err(f"{path}.for_each", f"unknown reference {expr} (no such field in {where})")
        elif not is_array_schema(schema):
            self.err(f"{path}.for_each", f"{expr} must be declared as an array in {where}")
        else:
            node["_item_schema"] = array_items_schema(schema)

    # -- conditions -----------------------------------------------------------

    def _when_deps(self, node: dict, key: str, deps: list[str], pool: dict[str, dict]) -> None:
        """A node named in ``when`` must finish first; add the edge if the author did not."""
        if "when" not in node:
            return
        expr = parse_when(node["when"])
        if not isinstance(expr, WhenExpr):
            return
        k = expr.ref.key
        if expr.ref.kind in ("node", "group", "projection", "count") and k in pool \
                and k != key and k not in deps:
            deps.append(k)

    def _upstream(self, key: str, group: str | None) -> tuple[set[str], set[str]]:
        if group is None:
            return _ancestors(self.deps, key), set()
        return _ancestors(self.deps, group), _ancestors(self.child_deps[group], key)

    def _when(self, node: dict, path: str, key: str, *, group: str | None) -> None:
        if "when" not in node:
            return
        wpath = f"{path}.when"
        expr = parse_when(node["when"])
        if isinstance(expr, str):  # pragma: no cover - pass 1 reports it
            self.err(wpath, expr)
            return
        ancestors, sibling_anc = self._upstream(key, group)
        before = len(self.errors)
        self._ref(expr.ref, wpath, group, ancestors, sibling_anc)
        if len(self.errors) > before or expr.op is None or expr.literal is None:
            # null is a fair comparison for any field: a missing field is null.
            return
        self._check_literal(expr, self._ref_schema(expr.ref, group), wpath)

    def _ref_schema(self, ref: Ref, group: str | None) -> Any:
        """The schema of an already checked reference's value."""
        if ref.kind == "input":
            return resolve_path(self.input_schema, ref.path)
        if ref.kind == "item":
            return resolve_path(self.top[group].get("_item_schema", ANY), ref.path) if group else ANY
        if ref.kind in ("item_index", "count"):
            return {"type": "integer"}
        if ref.kind in ("group", "projection"):
            return {"type": "array"}
        key = ref.key or ""
        kids = self.children.get(group, {}) if group is not None else {}
        target = kids.get(key) or self.top.get(key) or {}
        return resolve_path(target.get("output_schema") or ANY, ref.path)

    def _check_literal(self, expr: WhenExpr, schema: Any, path: str) -> None:
        if schema is ANY or not isinstance(schema, dict):
            return
        lit = expr.literal
        if isinstance(lit, bool):
            lit_types = {"boolean"}
        elif isinstance(lit, int):
            lit_types = {"integer", "number"}
        elif isinstance(lit, float):
            lit_types = {"number"} | ({"integer"} if lit.is_integer() else set())
        else:
            lit_types = {"string"}
        types = _types(schema)
        shown = json.dumps(lit, ensure_ascii=False)
        if types and not types & lit_types:
            if types - {"null"} == {"boolean"} and "string" in lit_types:
                self.err(path, f"{expr.ref.expr} is true or false; compare with true or false "
                               f"without quotes, not {shown}")
            else:
                self.warn(path, f"{expr.ref.expr} is declared as {'/'.join(sorted(types))}, "
                                f"so it never equals {shown}")
            return
        enum = schema.get("enum")
        if isinstance(enum, list) and enum and not any(json_equal(lit, v) for v in enum):
            self.warn(path, f"{shown} is not one of the values {expr.ref.expr} may take")

    # -- prompts --------------------------------------------------------------

    def _prompt(self, node: dict, path: str, key: str, *, group: str | None) -> None:
        prompt = node.get("prompt")
        if not isinstance(prompt, str):
            return
        ancestors, sibling_anc = self._upstream(key, group)
        total_chars = 0
        warned: set[str] = set()
        for raw, ref in iter_refs(prompt):
            if isinstance(ref, str):
                self.err(f"{path}.prompt", ref)
                continue
            chars = self._ref(ref, f"{path}.prompt", group, ancestors, sibling_anc)
            if chars is not None:
                total_chars += chars
                self._warn_conditional(ref, f"{path}.prompt", group, warned)
        limit = self.settings.get("inputs_token_limit") or DEFAULT_SETTINGS["inputs_token_limit"]
        tokens = chars_to_tokens(total_chars)
        if tokens > limit:
            self.warn(
                f"{path}.prompt",
                f"Inputs may reach ~{tokens} tokens (limit {limit}); a run fails this node "
                "if they really do — project single fields (nodes.<group>[*].output.<field>) "
                "or bound the schema (maxItems, maxLength)",
            )

    def _warn_conditional(self, ref: Ref, path: str, group: str | None, warned: set[str]) -> None:
        """A prompt quoting a node with ``when``: that output is null when it is not taken."""
        key = ref.key
        if ref.kind not in ("node", "group", "projection") or not key or key in warned:
            return
        kids = self.children.get(group, {}) if group is not None else {}
        target = kids.get(key) or self.top.get(key) or {}
        if target.get("when"):
            warned.add(key)
            self.warn(path, f"nodes.{key} has a when condition; its output may be null")

    def _ref(
        self, ref: Ref, path: str, group: str | None,
        ancestors: set[str], sibling_anc: set[str],
    ) -> int | None:
        """Check one reference; return its size estimate in characters."""
        if ref.kind == "input":
            schema = resolve_path(self.input_schema, ref.path)
            if schema is None:
                self.err(path, f"unknown reference {ref.expr} (not in input_schema)")
                return None
            return estimate_chars(schema)
        if ref.kind in ("item", "item_index"):
            if group is None:
                self.err(path, f"{ref.expr} is only available inside a group")
                return None
            if ref.kind == "item_index":
                return 5
            item_schema = self.top[group].get("_item_schema", ANY)
            schema = resolve_path(item_schema, ref.path)
            if schema is None:
                self.err(path, f"unknown reference {ref.expr} (not in the for_each item schema)")
                return None
            return estimate_chars(schema)

        key = ref.key or ""
        # Inside a group a sibling reference means the same copy.
        if group is not None and key in self.children.get(group, {}):
            if ref.kind != "node":
                self.err(path, f"{ref.expr}: {key} is a node of this group, use nodes.{key}.output")
                return None
            if key not in sibling_anc:
                self.err(path, f"{ref.expr}: {key} is not upstream of this node (add it to depends_on)")
                return None
            return self._output_ref(self.children[group][key], ref, path)
        if key in self.child_group:
            self.err(path, f"{ref.expr}: {key} is inside group {self.child_group[key]}; reference the group")
            return None
        target = self.top.get(key)
        if target is None:
            self.err(path, f"unknown reference {ref.expr}")
            return None
        if key not in ancestors:
            self.err(path, f"{ref.expr}: {key} is not upstream of this node (add it to depends_on)")
            return None
        ttype = target.get("type")
        if ref.kind == "node":
            if ttype == NODE_GROUP:
                self.err(path, f"{ref.expr}: {key} is a group; use nodes.{key} or nodes.{key}[*].output…")
                return None
            return self._output_ref(target, ref, path)
        if ttype != NODE_GROUP:
            if ref.kind == "group":
                self.err(path, f"{ref.expr}: use nodes.{key}.output")
            else:
                self.err(path, f"{ref.expr}: {key} is not a group")
            return None
        items = target.get("max_items") or MAX_GROUP_ITEMS
        if ref.kind == "count":
            return 5
        sink_key = group_sink(target)
        sink = self.children.get(key, {}).get(sink_key or "")
        if sink is None:
            self.err(
                path,
                f"{ref.expr}: group {key} has several final nodes; set its \"output\" "
                "to the node whose output stands for a copy",
            )
            return None
        if sink.get("type") != NODE_AGENT or sink.get("output_schema") is None:
            self.err(path, f"{ref.expr}: the output node {sink_key} of group {key} has no output_schema")
            return None
        if ref.kind == "group":
            return items * (estimate_chars(sink["output_schema"]) + 40)
        schema = resolve_path(sink["output_schema"], ref.path)
        if schema is None:
            self.err(path, f"unknown reference {ref.expr} (not in {sink_key}.output_schema)")
            return None
        return items * (estimate_chars(schema) + 2)

    def _output_ref(self, target: dict, ref: Ref, path: str) -> int | None:
        if target.get("type") != NODE_AGENT:
            self.err(path, f"{ref.expr}: {target.get('key')} is not an agent node and has no output")
            return None
        schema = target.get("output_schema")
        if schema is None:
            self.err(path, f"{ref.expr}: {target.get('key')} has no output_schema")
            return None
        sub = resolve_path(schema, ref.path)
        if sub is None:
            self.err(path, f"unknown reference {ref.expr} (not in {target.get('key')}.output_schema)")
            return None
        return estimate_chars(sub)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def validate_spec(spec: Any) -> ValidationResult:
    """Validate a template spec; never raises."""
    result = _Validator(spec).run()
    if result.spec is not None:
        _strip_private(result.spec)
    return result


def require_valid(spec: Any) -> ValidationResult:
    result = validate_spec(spec)
    if not result.ok:
        raise SpecError(result.errors)
    return result


def _strip_private(spec: dict) -> None:
    for node in spec.get("nodes") or []:
        if isinstance(node, dict):
            node.pop("_item_schema", None)


# ---------------------------------------------------------------------------
# Accessors used by the run engine (on an already validated spec)
# ---------------------------------------------------------------------------


def top_nodes(spec: dict) -> dict[str, dict]:
    return {n["key"]: n for n in spec.get("nodes") or []}


def find_node(spec: dict, key: str) -> tuple[dict | None, dict | None]:
    """Return ``(node, group)`` for *key*; group is None for a top-level node."""
    for n in spec.get("nodes") or []:
        if n.get("key") == key:
            return n, None
        if n.get("type") == NODE_GROUP:
            for c in n.get("nodes") or []:
                if c.get("key") == key:
                    return c, n
    return None, None


def settings_of(spec: dict) -> dict:
    out = dict(DEFAULT_SETTINGS)
    out.update(spec.get("settings") or {})
    return out
