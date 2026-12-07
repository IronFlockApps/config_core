"""The asset-model tools: connections, asset types (as YAML documents) and
assets with their own datapoint rows (collector_core >= 4.0 tables).

Same envelope, never-raise wrapping, dry runs, no-change skips, read-back
verification, secret hygiene and toasts as the ``assets`` tools in
``handlers.py``; what differs is the data model:

* Entities are keyed by generated ids (UUIDs) and a name is a label. The
  tools generate the id when the caller gives none; a datapoint gets a short
  readable id made from its name (``model_rows.datapoint_id_from_name``).
* Types and assets belong to the project, connections to a gateway. A tool
  call is addressed to one gateway (``device_key``), and a gateway's tools
  change only that gateway's connections and the assets on them; types and
  assets without a connection can be changed through any gateway.
* ``configured_by`` is stamped on every row: "agent" by default, "board"
  when a board widget calls the tool with ``configured_by: "board"``.

Every operation either rejects before writing anything (validation runs
over everything first, also for the combined "connection and asset" call)
or writes its rows in order and reports what landed.
"""

import asyncio
import difflib
import re

from . import model_rows as mr
from .collector import _coerce_core
from .handlers import (
    ASSET_NAME_PATTERN,
    SECRET_HINT,
    _coerce_bool,
    _drop_secret_echoes,
    _failed,
    _finish,
    _link_failed,
    _ok,
    _parse_bool_param,
    _parse_object_param,
    _rejected,
    _row_size_problem,
    _rpc_wrap,
    _run_hook,
    _same_gateway,
    _same_tsp,
    _secret_scan,
    _suggest,
)
from .model_store import (
    ASSET_DATAPOINTS,
    ASSET_TYPES,
    ASSETS,
    CONNECTIONS,
    KEYS,
    RESOLVED,
    STATUS,
    TYPE_DATAPOINTS,
)
from .store import (
    PLATFORM_COLUMNS,
    RUNTIME_KEYS,
    normalized_diff,
    now_iso,
    strip_platform,
)

# The core's connection columns; every other column belongs to the app and
# is declared with register_asset_model_tools(connection_columns=...).
CONNECTION_CORE_COLUMNS = ("name", "collect_interval", "enabled", "demo_mode")
CONNECTION_DEFAULTS = {"collect_interval": 5, "enabled": True, "demo_mode": False}
ASSET_COLUMNS = (
    "name", "asset_type_id", "parent_asset_id", "connection_id",
    "address_params", "description", "enabled",
)
ASSET_DEFAULTS = {"enabled": True}
TYPE_COLUMNS = ("name", "description", "parent_type_id")
PRESET_COLUMNS = ("preset", "preset_version")
ACTORS = ("agent", "board")
ACTOR_LABELS = {"agent": "AI assistant", "board": "A board form"}

MAX_DATAPOINTS = 1000          # per type document or asset list
RESOLVED_RETURN_CAP = 500      # resolved rows in a get_asset response
_PRESET_ID = re.compile(r"^[^\s]{1,100}$")

# What a type document may say at its top level.
_DOCUMENT_KEYS = (
    "id", "asset_type_id", "name", "description", "parent", "parent_type_id",
    "defaults", "datapoints", "preset", "preset_version",
)


class ModelConfig:
    """Per-registration settings of the asset-model tools (internal)."""

    def __init__(self, connection_columns=(), validate_connection=None,
                 validate_datapoint=None, secret_columns=(),
                 name_pattern=ASSET_NAME_PATTERN, max_connections=200,
                 max_assets=1000, max_types=500, foreign_parents=False):
        self.connection_columns = tuple(
            c for c in connection_columns
            if c not in CONNECTION_CORE_COLUMNS
            and c not in ("connection_id", "gateway_id", "configured_by",
                          "deleted", "tsp")
        )
        self.validate_connection = validate_connection
        self.validate_datapoint = validate_datapoint
        self.secret_columns = tuple(secret_columns or ())
        self.name_pattern = re.compile(name_pattern)
        self.max_connections = max_connections
        self.max_assets = max_assets
        self.max_types = max_types
        self.foreign_parents = foreign_parents
        self.lock = asyncio.Lock()

    @property
    def connection_allowed(self):
        return CONNECTION_CORE_COLUMNS + self.connection_columns


# ==========================================================================
# Plumbing
# ==========================================================================

class _Reject(Exception):
    """Carries a finished response out of a nested pipeline step."""

    def __init__(self, response):
        super().__init__(response.get("code"))
        self.response = response


def _reject(code, problems, hint, **extra):
    raise _Reject(_rejected(code, problems, hint, **extra))


def _guarded(fn):
    async def inner(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except _Reject as r:
            return r.response
    inner.__name__ = fn.__name__
    inner.__doc__ = fn.__doc__
    return inner


class _Snapshot:
    """The rows one call reads, each table at most once (per filter)."""

    def __init__(self, store):
        self.store = store
        self._cache = {}

    async def rows(self, table, **equals):
        key = (table, tuple(sorted(equals.items())))
        if key not in self._cache:
            rows, err = await self.store.read(table, **equals)
            if err is not None:
                raise _Reject(_link_failed(err))
            self._cache[key] = rows
        return self._cache[key]


def _live(rows):
    return [r for r in rows if not r.get("deleted")]


def _index(rows, column):
    return {str(r.get(column)): r for r in rows if r.get(column) is not None}


def _bool_param(value, name):
    flag, problem = _parse_bool_param(value, name)
    if problem:
        _reject("invalid_value", [problem], "Pass a boolean.")
    return flag


def _actor(value):
    if value is None or value == "":
        return "agent"
    if value in ACTORS:
        return value
    _reject("invalid_value",
            ["configured_by must be \"agent\" or \"board\""],
            "Leave configured_by out; only a board widget sends \"board\".")


def _object(value, name):
    parsed, problem = _parse_object_param(value, name)
    if problem:
        _reject("invalid_value", [problem], f"Pass {name} as an object.")
    return dict(parsed or {})


def _find(rows, column, ref, noun, tool, prefer=None):
    """The latest row whose ``column`` is ``ref``, or else the live row
    named exactly ``ref`` (callers may name an entity instead of giving its
    id; among several, the one ``prefer(row)`` picks). Rejects with
    suggestions when neither exists."""
    if not isinstance(ref, str) or not ref.strip():
        _reject("invalid_value", [f"{column} is required"],
                f"Pass the {noun}'s {column} from {tool}.")
    ref = ref.strip()
    by_id = _index(rows, column)
    if ref in by_id:
        return by_id[ref]
    lowered = ref.lower()
    if lowered in by_id:
        return by_id[lowered]
    named = [r for r in _live(rows) if (r.get("name") or "").strip() == ref]
    if len(named) > 1 and prefer is not None:
        named = [r for r in named if prefer(r)] or named
    if len(named) == 1:
        return named[0]
    names = sorted({r.get("name") for r in _live(rows) if r.get("name")})
    suggestions = _suggest(ref, names)
    _reject(
        "not_found", [f"{noun} {ref!r} not found"],
        f"No {noun} with that id or name. Call {tool} to see what exists."
        + (f" Closest names: {', '.join(suggestions)}." if suggestions else ""),
        suggestions=suggestions,
    )


def _meta(row):
    return {
        "tsp": row.get("tsp"),
        "last_changed_by": row.get("authid"),
        "configured_by": row.get("configured_by"),
    }


def _check_expected(expected_tsp, row, tool):
    if expected_tsp is not None and not _same_tsp(expected_tsp, row.get("tsp")):
        raise _Reject({
            "ok": False,
            "status": "conflict",
            "code": "conflict",
            "problems": [
                f"the row changed since you read it (your expected_tsp "
                f"{expected_tsp!r}, current {row.get('tsp')!r})"
            ],
            "current": strip_platform(row),
            "current_tsp": row.get("tsp"),
            "last_changed_by": row.get("authid"),
            "hint": f"Re-read with {tool} and re-apply on the fresh values if still wanted.",
        })


def _partition(fields, key_column, key_value, allowed):
    """Split a caller's fields: platform columns and configured_by are
    dropped and listed in ``ignored``; the id may only echo the current
    one; ``deleted`` belongs to the delete tool. Unknown columns reject
    with suggestions."""
    clean, problems, ignored = {}, [], []
    for key, value in fields.items():
        if key in PLATFORM_COLUMNS or key in RUNTIME_KEYS or key == "configured_by":
            ignored.append(key)
            continue
        if key == key_column:
            if key_value is not None and str(value).strip().lower() == str(key_value).lower():
                ignored.append(key)
            else:
                problems.append(
                    f"{key_column} is the generated id and never changes"
                )
            continue
        if key == "deleted":
            # An echo of a live row's flag (an undo from 'previous') is
            # harmless; only the delete tool deletes.
            if value is None or value is False:
                ignored.append(key)
            else:
                problems.append("deleted cannot be set here - use the delete tool")
            continue
        clean[key] = value
    if problems:
        raise _Reject(_finish(
            _rejected("protected_column", problems,
                      "Remove the protected fields and retry."),
            ignored=ignored,
        ))
    unknown = sorted(k for k in clean if k not in allowed)
    if unknown:
        problems = []
        for key in unknown:
            close = difflib.get_close_matches(key, allowed, n=1, cutoff=0.6)
            problems.append(
                f"{key!r} is not a column here"
                + (f" - did you mean {close[0]!r}?" if close else "")
            )
        raise _Reject(_finish(
            _rejected("invalid_value", problems,
                      f"Allowed columns: {', '.join(allowed)}."),
            ignored=ignored,
        ))
    return clean, ignored


def _check_entity_name(cfg, name, noun):
    if not isinstance(name, str) or not name.strip():
        _reject("invalid_name", [f"the {noun} needs a name"],
                f"{noun.capitalize()} names must match {cfg.name_pattern.pattern}.")
    name = name.strip()
    if not cfg.name_pattern.fullmatch(name):
        _reject("invalid_name",
                [f"name {name!r} is invalid: it must match {cfg.name_pattern.pattern}"],
                f"{noun.capitalize()} names must match {cfg.name_pattern.pattern}.")
    return name


def _check_type_name(name):
    if not isinstance(name, str) or not name.strip():
        _reject("invalid_name", ["the type needs a name"],
                "Give the type a name (one line, at most 100 characters).")
    name = name.strip()
    if len(name) > mr.TYPE_NAME_MAX or "\n" in name or "\r" in name:
        _reject("invalid_name", [f"type name {name[:40]!r}... is invalid: one line, at most "
                                 f"{mr.TYPE_NAME_MAX} characters"],
                "Shorten the name.")
    return name


def _similar_names(name, rows, noun, own_id_column=None, own_id=None):
    warnings = []
    for row in _live(rows):
        other = (row.get("name") or "").strip()
        if own_id_column and str(row.get(own_id_column)) == str(own_id):
            continue
        if other and other != name and other.casefold() == name.casefold():
            warnings.append(f"a similarly named {noun} {other!r} already exists")
    return warnings


def _entity_id(given, noun, preset=False):
    """(id, generated): a caller's id (a UUID; a preset's fixed id may be
    any text without spaces) or a new UUID."""
    if given is None or given == "":
        return mr.new_id(), True
    if preset:
        if not isinstance(given, str) or not _PRESET_ID.fullmatch(given.strip()):
            _reject("invalid_value", [f"{noun} id {given!r} is invalid"],
                    "A preset's fixed id is text without spaces, at most 100 characters.")
        return given.strip(), False
    canonical, problem = mr.canonical_uuid(given)
    if problem:
        _reject("invalid_value", [f"{noun} id {problem}"],
                "Leave the id out to have one generated, or pass a UUID.")
    return canonical, False


def _one_id(param, fields, column):
    """The id passed as a parameter or inside fields; both must agree."""
    in_fields = fields.pop(column, None)
    if param not in (None, "") and in_fields not in (None, "") \
            and str(param).strip().lower() != str(in_fields).strip().lower():
        _reject("invalid_value", [f"{column} is given twice with different values"],
                f"Pass {column} once.")
    return param if param not in (None, "") else in_fields


def _null_stale(row, existing, keep=()):
    """A revived id: null every column of the dead row the new one does not
    set, so the carry-over merge cannot bring stale values back."""
    if existing is None or not existing.get("deleted"):
        return row
    for column in strip_platform(existing):
        if column not in row and column not in keep:
            row[column] = None
    return row


async def _hook_or_pass(hook, value, *args, what):
    if hook is None:
        return dict(value), []
    return await _run_hook(hook, dict(value), *args, what=what)


def _on_this_gateway(store, connection):
    return connection is not None and _same_gateway(connection.get("gateway_id"),
                                                    store.device_key)


# ---------------------------------------------------------------- writing

def _stamp(row, actor, deleted=False):
    row = {k: v for k, v in row.items()
           if k not in PLATFORM_COLUMNS and k not in RUNTIME_KEYS}
    row["deleted"] = deleted
    row["configured_by"] = actor
    row["tsp"] = now_iso()
    return row


def _key_of(table, row):
    return tuple(str(row.get(c)) for c in KEYS[table])


async def _apply(store, actor, writes, what, user_what):
    """Append ``writes`` (a list of ``(table, payload)``) in order and read
    them back. Returns ``(summary, failure_response)``; a failed append
    stops there and the response lists what landed before it."""
    written = []
    for table, payload in writes:
        acked, err = await store.append(table, payload)
        if not acked:
            await store.notify(
                f"{what} failed: {err}", level="warn",
                user_message=(
                    f"{ACTOR_LABELS[actor]} could not {user_what} - platform "
                    "connection problem."
                ),
            )
            return None, _failed(
                "write_failed", err,
                "The write was not acknowledged - it may rarely have landed "
                "anyway; read the rows again before retrying"
                + (" (some rows were written - see written)." if written else "."),
                written=[{"table": t, "key": list(_key_of(t, p))} for t, p in written],
                not_written=[{"table": t, "key": list(_key_of(t, p))}
                             for t, p in writes[len(written):]],
            )
        written.append((table, payload))

    groups = {}
    for table, payload in written:
        narrow_column = KEYS[table][0]
        narrow = (table, narrow_column, str(payload[narrow_column]))
        groups.setdefault(narrow, {})[_key_of(table, payload)] = payload["tsp"]
    superseded, unverified = [], 0
    for (table, column, value), keys in groups.items():
        verdicts = await store.verify(table, keys, **{column: value})
        for key, (verdict, row, detail) in verdicts.items():
            if verdict == "superseded":
                superseded.append({"table": table, "key": list(key),
                                   "detail": detail,
                                   "current": strip_platform(row or {})})
            elif verdict != "verified":
                unverified += 1
    if actor == "agent":
        await store.notify(f"agent {what}", level="info",
                           user_message=f"AI assistant {user_what}."[:500])
    summary = {"verified": not superseded and not unverified,
               "rows_written": len(written)}
    if superseded:
        summary["superseded"] = superseded
    if unverified:
        summary["unverified_rows"] = unverified
    return summary, None


def _done(status, hint, summary, **extra):
    """The response of an applied write."""
    if summary.get("superseded"):
        hint = ("The write landed, but a newer write by someone else came "
                "after it - re-read and re-apply if your change is still "
                "wanted. " + hint)
    elif summary.get("unverified_rows"):
        hint += (" Some rows could not be read back yet - read again in a "
                 "few seconds to confirm.")
    return _ok(status, hint, changed=True, **summary, **extra)


def _preview(rows):
    preview = []
    for table, row in rows:
        row = dict(row)
        row["tsp"] = "<stamped at write>"
        preview.append({"table": table, "row": row})
    return preview


# ==========================================================================
# Connections
# ==========================================================================

def _coerce_connection(cfg, fields):
    coerced, problems = _coerce_core(
        {k: v for k, v in fields.items() if k in CONNECTION_CORE_COLUMNS}
    )
    result = dict(fields)
    result.update(coerced)
    return result, problems


async def _connection_name_check(store, cfg, snap, name, own_id):
    rows = await snap.rows(CONNECTIONS)
    clash = [
        r for r in _live(rows)
        if (r.get("name") or "").strip() == name
        and _same_gateway(r.get("gateway_id"), store.device_key)
        and str(r.get("connection_id")) != str(own_id)
    ]
    if clash:
        _reject("already_exists",
                [f"connection {name!r} already exists on this gateway"],
                "Connection names are unique per gateway - choose another name, "
                "or update the existing connection.",
                connection=strip_platform(clash[0]))
    warnings = []
    for row in _live(rows):
        other = (row.get("name") or "").strip()
        if str(row.get("connection_id")) == str(own_id) or not other:
            continue
        if other == name:
            warnings.append(
                f"gateway {row.get('gateway_id')} has a connection named {name!r} too"
            )
        elif other.casefold() == name.casefold() and \
                _same_gateway(row.get("gateway_id"), store.device_key):
            warnings.append(f"a similarly named connection {other!r} already exists")
    return warnings


def _restamp_connection(cfg, store, config, connection_id, actor, candidate):
    """The row to write from what the app's hook returned: the allowed
    columns only (a stored column nobody declared is left alone), the key
    and the gateway forced, configured_by and tsp stamped. A column the
    hook ADDED that is not allowed is an app bug."""
    extra = sorted(
        k for k in config
        if k not in cfg.connection_allowed and k not in candidate
        and k not in PLATFORM_COLUMNS and k not in RUNTIME_KEYS
    )
    if extra:
        _reject("validation_error",
                [f"the app's connection validation returned unknown column(s) "
                 f"{', '.join(extra)}"],
                "This is an app-side validator bug; report it.")
    row = {k: v for k, v in config.items() if k in cfg.connection_allowed}
    row, problems = _coerce_connection(cfg, row)
    if problems:
        _reject("validation_error",
                [f"the app's connection validation returned an invalid value - {p}"
                 for p in problems],
                "This is an app-side validator bug; report it.")
    row["connection_id"] = connection_id
    row["gateway_id"] = store.device_key
    return _stamp(row, actor)


async def _plan_connection_create(store, cfg, snap, fields, connection_id, actor):
    fields = _object(fields, "fields")
    given = _one_id(connection_id, fields, "connection_id")
    rows = await snap.rows(CONNECTIONS)
    cid, _ = _entity_id(given, "connection")
    existing = _index(rows, "connection_id").get(cid)
    if existing is not None and not existing.get("deleted"):
        _reject("already_exists", [f"connection {cid} already exists"],
                "Use update_connection to change it.",
                connection=strip_platform(existing))
    gateway = fields.pop("gateway_id", None)
    if gateway is not None and not _same_gateway(gateway, store.device_key):
        _reject("protected_column",
                [f"this tool creates connections on gateway {store.device_key} only"],
                "Call create_connection with the device_key of the gateway that "
                "should open the connection.")
    clean, ignored = _partition(fields, "connection_id", cid, cfg.connection_allowed)
    if gateway is not None:
        ignored.append("gateway_id")
    clean, echoes = _drop_secret_echoes(clean, existing)
    ignored += echoes
    name = _check_entity_name(cfg, clean.get("name"), "connection")
    clean["name"] = name
    warnings = await _connection_name_check(store, cfg, snap, name, cid)
    if existing is not None:
        warnings.append(f"connection {cid} was deleted before - creating it revives the id")
    clean, problems = _coerce_connection(cfg, clean)
    if problems:
        raise _Reject(_finish(_rejected("invalid_value", problems, "Fix the listed values."),
                              ignored=ignored))
    problems = _secret_scan(clean)
    if problems:
        raise _Reject(_finish(_rejected("secret_rejected", problems, SECRET_HINT),
                              ignored=ignored))
    candidate = dict(CONNECTION_DEFAULTS)
    candidate.update(clean)
    candidate.update(connection_id=cid, gateway_id=store.device_key)
    config, problems = await _hook_or_pass(cfg.validate_connection, candidate, None,
                                           what="connection validation")
    if problems:
        raise _Reject(_finish(
            _rejected("validation_error", problems,
                      "Fix every listed problem and retry (dry_run first)."),
            ignored=ignored))
    row = _restamp_connection(cfg, store, config, cid, actor, candidate)
    row = _null_stale(row, existing, keep=echoes)
    size = _row_size_problem(row)
    if size:
        _reject("limit_exceeded", [size], "Reduce the configuration size.")
    mine = [r for r in _live(rows) if _same_gateway(r.get("gateway_id"), store.device_key)]
    if len(mine) >= cfg.max_connections:
        _reject("limit_exceeded",
                [f"this gateway already has {len(mine)} connections (limit "
                 f"{cfg.max_connections})"],
                "Delete unused connections first.")
    return {"row": row, "id": cid, "warnings": warnings, "ignored": ignored}


@_guarded
async def list_connections(store, cfg, all_gateways=False, include_deleted=False):
    all_gateways = _bool_param(all_gateways, "all_gateways")
    include_deleted = _bool_param(include_deleted, "include_deleted")
    snap = _Snapshot(store)
    rows = await snap.rows(CONNECTIONS)
    assets = _live(await snap.rows(ASSETS))
    on = {}
    for asset in assets:
        on.setdefault(str(asset.get("connection_id")), []).append(asset)
    entries = []
    for row in rows:
        if row.get("deleted") and not include_deleted:
            continue
        if not all_gateways and not _same_gateway(row.get("gateway_id"), store.device_key):
            continue
        entry = strip_platform(row)
        entry["assets"] = sorted(
            ({"asset_id": a.get("asset_id"), "name": a.get("name")}
             for a in on.get(str(row.get("connection_id")), [])),
            key=lambda a: a["name"] or "",
        )
        entries.append(entry)
    entries.sort(key=lambda e: (bool(e.get("deleted")), str(e.get("gateway_id")),
                                e.get("name") or ""))
    hint = ("Fetch one connection with get_connection, or an asset on it with "
            "get_asset." if entries else
            "No connections on this gateway yet - create one with "
            "create_connection, or a connection and its asset in one step with "
            "create_asset_with_connection (dry_run first).")
    return _ok("ok", hint, count=len(entries), connections=entries)


@_guarded
async def get_connection(store, cfg, connection_id=None):
    snap = _Snapshot(store)
    row = _find(await snap.rows(CONNECTIONS), "connection_id", connection_id,
                "connection", "list_connections",
                prefer=lambda r: _on_this_gateway(store, r))
    cid = row.get("connection_id")
    if row.get("deleted"):
        return _ok("ok", "The connection was deleted. create_connection with this "
                   "connection_id revives it.",
                   found=True, deleted=True, connection=strip_platform(row))
    assets = [a for a in _live(await snap.rows(ASSETS))
              if str(a.get("connection_id")) == str(cid)]
    warnings = []
    statuses = {}
    status_rows, err = await store.read(STATUS, connection_id=cid)
    if err is not None:
        warnings.append(f"asset status unavailable: {err}")
    for status in status_rows:
        statuses[str(status.get("asset_id"))] = status
    listed = []
    for asset in sorted(assets, key=lambda a: a.get("name") or ""):
        status = statuses.get(str(asset.get("asset_id"))) or {}
        listed.append({
            "asset_id": asset.get("asset_id"), "name": asset.get("name"),
            "asset_type_id": asset.get("asset_type_id"),
            "enabled": asset.get("enabled"),
            "status": status.get("status") or "unknown",
            "detail": status.get("detail"),
        })
    hint = ("To modify, call update_connection with ONLY the fields to change "
            f"and expected_tsp={row.get('tsp')!r}.")
    if not _on_this_gateway(store, row):
        hint += (f" It belongs to gateway {row.get('gateway_id')}: change it "
                 "through that gateway's tools.")
    return _finish(_ok("ok", hint, found=True, connection=strip_platform(row),
                       assets=listed, _meta=_meta(row)), warnings=warnings)


@_guarded
async def create_connection(store, cfg, fields=None, connection_id=None,
                            dry_run=False, configured_by=None):
    dry_run = _bool_param(dry_run, "dry_run")
    actor = _actor(configured_by)
    snap = _Snapshot(store)
    plan = await _plan_connection_create(store, cfg, snap, fields, connection_id, actor)
    row = plan["row"]
    if dry_run:
        return _finish(_ok("dry_run",
                           "Valid - nothing was written. Show this to the user, "
                           "then re-call with dry_run=false to apply.",
                           changed=True, connection_id=plan["id"],
                           would_write=_preview([(CONNECTIONS, row)])[0]["row"]),
                       warnings=plan["warnings"], ignored=plan["ignored"])
    summary, failure = await _apply(
        store, actor, [(CONNECTIONS, row)],
        f"created connection {row['name']!r}",
        f"created connection '{row['name']}'")
    if failure:
        return failure
    return _finish(_done(
        "applied",
        "Created. Add the machines it serves with create_asset (connection_id "
        "below); the gateway opens the connection once an asset on it has "
        "datapoints.",
        summary, created=True, connection_id=plan["id"], applied=row),
        warnings=plan["warnings"], ignored=plan["ignored"])


@_guarded
async def update_connection(store, cfg, connection_id=None, changes=None,
                            expected_tsp=None, dry_run=False, configured_by=None):
    dry_run = _bool_param(dry_run, "dry_run")
    actor = _actor(configured_by)
    changes = _object(changes, "changes")
    if not changes:
        _reject("invalid_value", ["changes must contain at least one field"],
                "Pass ONLY the fields to change, e.g. {\"collect_interval\": 30}.")
    snap = _Snapshot(store)
    existing = _find(await snap.rows(CONNECTIONS), "connection_id", connection_id,
                     "connection", "list_connections",
                     prefer=lambda r: _on_this_gateway(store, r))
    cid = existing.get("connection_id")
    if existing.get("deleted"):
        _reject("not_found", [f"connection {cid} was deleted"],
                "create_connection with this connection_id revives it.",
                previous=strip_platform(existing))
    if not _on_this_gateway(store, existing):
        _reject("other_gateway",
                [f"connection {existing.get('name')!r} belongs to gateway "
                 f"{existing.get('gateway_id')}"],
                "Call update_connection with that gateway's device_key. Moving a "
                "connection to another gateway is done on the board.")
    _check_expected(expected_tsp, existing, "get_connection")
    gateway = changes.pop("gateway_id", None)
    if gateway is not None and not _same_gateway(gateway, store.device_key):
        _reject("protected_column",
                ["gateway_id cannot be changed through the assistant's tools"],
                "Moving a connection to another gateway is done on the board.")
    clean, ignored = _partition(changes, "connection_id", cid, cfg.connection_allowed)
    if gateway is not None:
        ignored.append("gateway_id")
    clean, echoes = _drop_secret_echoes(clean, existing)
    ignored += echoes
    if not clean:
        return _finish(_ok("no_change", "Every field you sent was a protected echo - "
                           "nothing to change.", changed=False), ignored=ignored)
    warnings = []
    if "name" in clean:
        clean["name"] = _check_entity_name(cfg, clean["name"], "connection")
        warnings += await _connection_name_check(store, cfg, snap, clean["name"], cid)
    clean, problems = _coerce_connection(cfg, clean)
    if problems:
        raise _Reject(_finish(_rejected("invalid_value", problems, "Fix the listed values."),
                              ignored=ignored))
    problems = _secret_scan(clean)
    if problems:
        raise _Reject(_finish(_rejected("secret_rejected", problems, SECRET_HINT),
                              ignored=ignored))
    candidate = strip_platform(existing)
    candidate.update(clean)
    config, problems = await _hook_or_pass(cfg.validate_connection, candidate,
                                           dict(existing), what="connection validation")
    if problems:
        raise _Reject(_finish(
            _rejected("validation_error", problems,
                      "Fix every listed problem and retry (dry_run first)."),
            ignored=ignored))
    row = _restamp_connection(cfg, store, config, cid, actor, candidate)
    allowed = cfg.connection_allowed
    changed = normalized_diff(
        {k: v for k, v in row.items() if k in allowed},
        {k: v for k, v in existing.items() if k in allowed},
    )
    if not changed:
        return _finish(_ok("no_change", "The connection is already configured this "
                           "way - nothing was written.", changed=False),
                       warnings=warnings, ignored=ignored)
    payload = {c: row.get(c) for c in changed}
    payload.update(connection_id=cid, deleted=False, configured_by=actor, tsp=row["tsp"])
    if dry_run:
        return _finish(_ok("dry_run", "Valid - nothing was written. Show the user the "
                           "change, then re-call with dry_run=false.",
                           changed=True, changed_fields=changed,
                           would_write=_preview([(CONNECTIONS, payload)])[0]["row"]),
                       warnings=warnings, ignored=ignored)
    summary_text = ", ".join(f"{c} {v['from']!r} -> {v['to']!r}"
                             for c, v in sorted(changed.items()))
    summary, failure = await _apply(
        store, actor, [(CONNECTIONS, payload)],
        f"updated connection {row.get('name')!r}: {summary_text}",
        f"updated connection '{row.get('name')}': {summary_text}")
    if failure:
        return failure
    return _finish(_done(
        "applied",
        "Updated - the gateway restarts the connection's session with the new "
        "settings; its assets flicker offline/online briefly.",
        summary, updated=True, connection_id=cid, changed_fields=changed,
        previous=strip_platform(existing)),
        warnings=warnings, ignored=ignored)


@_guarded
async def delete_connection(store, cfg, connection_id=None, expected_tsp=None,
                            dry_run=False, configured_by=None):
    dry_run = _bool_param(dry_run, "dry_run")
    actor = _actor(configured_by)
    snap = _Snapshot(store)
    existing = _find(await snap.rows(CONNECTIONS), "connection_id", connection_id,
                     "connection", "list_connections",
                     prefer=lambda r: _on_this_gateway(store, r))
    cid = existing.get("connection_id")
    if existing.get("deleted"):
        return _ok("no_change", "The connection is already deleted.", changed=False)
    if not _on_this_gateway(store, existing):
        _reject("other_gateway",
                [f"connection {existing.get('name')!r} belongs to gateway "
                 f"{existing.get('gateway_id')}"],
                "Call delete_connection with that gateway's device_key.")
    _check_expected(expected_tsp, existing, "get_connection")
    users = [a for a in _live(await snap.rows(ASSETS))
             if str(a.get("connection_id")) == str(cid)]
    if users:
        names = sorted(a.get("name") or a.get("asset_id") for a in users)
        _reject("in_use",
                [f"connection {existing.get('name')!r} still serves "
                 f"{len(users)} asset(s): {', '.join(names)}"],
                "Delete those assets or move them to another connection "
                "(update_asset connection_id) first.",
                assets=[{"asset_id": a.get("asset_id"), "name": a.get("name")}
                        for a in users])
    tombstone = {column: None for column in cfg.secret_columns}
    tombstone.update(connection_id=cid)
    tombstone = _stamp(tombstone, actor, deleted=True)
    if dry_run:
        return _ok("dry_run", f"Would delete connection {existing.get('name')!r}; "
                   "nothing was written. Confirm with the user, then re-call with "
                   "dry_run=false.", changed=True, previous=strip_platform(existing))
    summary, failure = await _apply(
        store, actor, [(CONNECTIONS, tombstone)],
        f"deleted connection {existing.get('name')!r}",
        f"deleted connection '{existing.get('name')}'")
    if failure:
        return failure
    return _done("deleted", "Deleted: the gateway closes the connection. To undo, "
                 "call create_connection with the values in 'previous' and the "
                 "same connection_id.",
                 summary, connection_id=cid, previous=strip_platform(existing))


# ==========================================================================
# Asset types
# ==========================================================================

def _type_chain_problem(type_id, parent_id, types_by_id):
    """A cycle message when ``parent_id`` (or one of its ancestors) is
    ``type_id`` itself, else None. Also returns warnings about a broken
    chain further up."""
    seen, chain, warnings = {type_id}, [], []
    current = parent_id
    while current:
        if current in seen:
            names = " -> ".join(chain + [current])
            return f"parent {parent_id} would make a cycle: {names}", warnings
        seen.add(current)
        chain.append(current)
        row = types_by_id.get(current)
        if row is None or row.get("deleted"):
            if current != parent_id:
                warnings.append(f"the ancestor type {current} does not exist or was deleted")
            break
        current = (row.get("parent_type_id") or "").strip() or None
    return None, warnings


def _type_document(type_row, dp_rows):
    """A type and its live datapoint rows as a document (see README)."""
    document = {"id": type_row.get("asset_type_id"), "name": type_row.get("name")}
    if not mr.empty(type_row.get("description")):
        document["description"] = type_row.get("description")
    if not mr.empty(type_row.get("parent_type_id")):
        document["parent"] = type_row.get("parent_type_id")
    for column in PRESET_COLUMNS:
        if not mr.empty(type_row.get(column)):
            document[column] = type_row.get(column)
    entries = [
        mr.row_to_entry(row, "type")
        for row in sorted(_live(dp_rows), key=lambda r: str(r.get("datapoint_id")))
    ]
    defaults, entries = mr.factor_defaults(entries)
    if defaults:
        document["defaults"] = defaults
    document["datapoints"] = entries
    return document


async def _ancestor_datapoints(snap, type_id, types_by_id):
    """{datapoint_id: row} of the live datapoints of the type's ancestors
    (for "unique within the type chain" and matching by name)."""
    found = {}
    seen = {type_id}
    current = (types_by_id.get(type_id) or {}).get("parent_type_id")
    while current and current not in seen:
        seen.add(current)
        row = types_by_id.get(current)
        if row is None or row.get("deleted"):
            break
        for dp in _live(await snap.rows(TYPE_DATAPOINTS, asset_type_id=current)):
            found.setdefault(str(dp.get("datapoint_id")), dp)
        current = row.get("parent_type_id")
    return found


@_guarded
async def list_types(store, cfg, include_deleted=False):
    include_deleted = _bool_param(include_deleted, "include_deleted")
    snap = _Snapshot(store)
    types = await snap.rows(ASSET_TYPES)
    by_id = _index(types, "asset_type_id")
    dps = _live(await snap.rows(TYPE_DATAPOINTS))
    assets = _live(await snap.rows(ASSETS))
    count, used = {}, {}
    for dp in dps:
        count[str(dp.get("asset_type_id"))] = count.get(str(dp.get("asset_type_id")), 0) + 1
    for asset in assets:
        key = str(asset.get("asset_type_id"))
        used[key] = used.get(key, 0) + 1
    entries = []
    for row in types:
        if row.get("deleted") and not include_deleted:
            continue
        tid = str(row.get("asset_type_id"))
        entry = strip_platform(row)
        parent = by_id.get(str(row.get("parent_type_id")))
        if parent is not None:
            entry["parent_name"] = parent.get("name")
        entry["datapoint_count"] = count.get(tid, 0)
        entry["asset_count"] = used.get(tid, 0)
        entries.append(entry)
    entries.sort(key=lambda e: (bool(e.get("deleted")), e.get("name") or ""))
    hint = ("Read a type as YAML with get_type; write one with put_type. Preset "
            "types (preset set) are read-only - derive a type from them with "
            "parent: <their id>." if entries else
            "No asset types yet - write one with put_type (dry_run first).")
    return _ok("ok", hint, count=len(entries), asset_types=entries)


@_guarded
async def get_type(store, cfg, asset_type_id=None):
    snap = _Snapshot(store)
    types = await snap.rows(ASSET_TYPES)
    row = _find(types, "asset_type_id", asset_type_id, "asset type", "list_types")
    tid = str(row.get("asset_type_id"))
    if row.get("deleted"):
        return _ok("ok", "The type was deleted. put_type with this id revives it.",
                   found=True, deleted=True, asset_type=strip_platform(row))
    dps = await snap.rows(TYPE_DATAPOINTS, asset_type_id=tid)
    document = _type_document(row, dps)
    by_id = _index(types, "asset_type_id")
    parent = by_id.get(str(row.get("parent_type_id")))
    children = sorted(t.get("name") or t.get("asset_type_id") for t in _live(types)
                      if str(t.get("parent_type_id")) == tid)
    used_by = sorted(
        ({"asset_id": a.get("asset_id"), "name": a.get("name")}
         for a in _live(await snap.rows(ASSETS)) if str(a.get("asset_type_id")) == tid),
        key=lambda a: a["name"] or "")
    hint = ("Change the type by editing this YAML and passing it whole to put_type "
            f"with expected_tsp={row.get('tsp')!r}: datapoints left out are "
            "deleted, a datapoint keeps its id when you rename it.")
    if not mr.empty(row.get("preset")):
        hint = ("This is a preset type and cannot be changed. Derive your own: "
                f"put_type with parent: {tid} and only what differs.")
    return _ok("ok", hint, found=True, asset_type=strip_platform(row),
               yaml=mr.dump_document(document),
               datapoint_count=len(document["datapoints"]),
               parent=({"asset_type_id": parent.get("asset_type_id"),
                        "name": parent.get("name")} if parent else None),
               children=children, used_by=used_by, _meta=_meta(row))


async def _plan_type(store, cfg, snap, document, asset_type_id, actor, preset=None):
    parsed, problem = mr.parse_document(document)
    if problem:
        _reject("invalid_value", [problem], "Pass the type as a YAML document.")
    if not isinstance(parsed, dict):
        _reject("invalid_value", ["the document must be a mapping with name and datapoints"],
                "See get_type for the format.")
    parsed = {str(k): v for k, v in parsed.items()}
    unknown = sorted(k for k in parsed if k not in _DOCUMENT_KEYS)
    if unknown:
        problems = []
        for key in unknown:
            if key in ("driver", "protocol"):
                problems.append(f"{key}: a type names no protocol - the connection "
                                "decides the driver")
            else:
                close = difflib.get_close_matches(key, _DOCUMENT_KEYS, n=1, cutoff=0.6)
                problems.append(f"{key!r} is not a key of a type document"
                                + (f" - did you mean {close[0]!r}?" if close else ""))
        _reject("invalid_value", problems,
                f"Top-level keys: {', '.join(_DOCUMENT_KEYS)}.")
    for a, b in (("id", "asset_type_id"), ("parent", "parent_type_id")):
        if parsed.get(a) not in (None, "") and parsed.get(b) not in (None, "") \
                and str(parsed[a]) != str(parsed[b]):
            _reject("invalid_value", [f"{a} and {b} disagree"], f"Give {a} once.")
    doc_id = parsed.get("id") or parsed.get("asset_type_id")
    if asset_type_id not in (None, "") and doc_id not in (None, "") \
            and str(asset_type_id).strip().lower() != str(doc_id).strip().lower():
        _reject("invalid_value",
                [f"asset_type_id {asset_type_id!r} and the document's id {doc_id!r} disagree"],
                "Pass the id once.")
    given = asset_type_id if asset_type_id not in (None, "") else doc_id

    types = await snap.rows(ASSET_TYPES)
    types_by_id = _index(types, "asset_type_id")
    match = None
    if given not in (None, ""):
        ref = str(given).strip()
        match = types_by_id.get(ref) or types_by_id.get(ref.lower())
        if match is None and preset is None:
            # A caller may name the type it replaces instead of its id.
            named = [t for t in _live(types) if (t.get("name") or "").strip() == ref]
            match = named[0] if len(named) == 1 else None
    if match is not None:
        tid = str(match.get("asset_type_id"))
    else:
        tid, _ = _entity_id(given, "asset type", preset=preset is not None)
    existing = types_by_id.get(tid)
    live_existing = existing if existing is not None and not existing.get("deleted") else None
    warnings = []

    doc_preset = parsed.get("preset")
    if preset is None:
        if live_existing is not None and not mr.empty(live_existing.get("preset")):
            _reject("preset",
                    [f"type {live_existing.get('name')!r} is part of the preset "
                     f"{live_existing.get('preset')!r} and cannot be changed"],
                    f"Derive your own type: put_type with parent: {tid} and only "
                    "the datapoints that differ.")
        if not mr.empty(doc_preset) or not mr.empty(parsed.get("preset_version")):
            _reject("preset", ["preset types are shipped by the app, not written here"],
                    "Leave preset and preset_version out, or derive from the preset "
                    "type with parent: <its id>.")
    else:
        if live_existing is not None and mr.empty(live_existing.get("preset")):
            _reject("preset", [f"type {tid} exists and is not a preset type"],
                    "A preset type needs an id of its own.")

    name = _check_type_name(parsed.get("name"))
    clash = [t for t in _live(types) if (t.get("name") or "").strip() == name
             and str(t.get("asset_type_id")) != tid]
    if clash:
        if preset is None:
            _reject("already_exists", [f"a type named {name!r} already exists"],
                    "Type names are unique - choose another name, or pass that "
                    "type's id to replace it.",
                    asset_type=strip_platform(clash[0]))
        warnings.append(f"a type named {name!r} already exists")
    warnings += _similar_names(name, types, "type", "asset_type_id", tid)

    parent_id = parsed.get("parent") or parsed.get("parent_type_id")
    parent_id = str(parent_id).strip() if parent_id not in (None, "") else None
    if parent_id is not None:
        parent = types_by_id.get(parent_id) or types_by_id.get(parent_id.lower())
        if parent is None:
            named = [t for t in _live(types) if (t.get("name") or "").strip() == parent_id]
            parent = named[0] if len(named) == 1 else None
        if parent is None or parent.get("deleted"):
            _reject("not_found",
                    [f"parent type {parent_id!r} "
                     + ("was deleted" if parent is not None else "does not exist")],
                    "Name an existing type as parent (list_types), or leave parent out.")
        parent_id = parent.get("asset_type_id")
        if parent_id == tid:
            _reject("cycle", ["a type cannot be its own parent"], "Choose another parent.")
        cycle, chain_warnings = _type_chain_problem(tid, parent_id, types_by_id)
        if cycle:
            _reject("cycle", [cycle], "Choose a parent that does not derive from this type.")
        warnings += chain_warnings

    description = parsed.get("description")
    if description is not None and not isinstance(description, str):
        description = str(description)

    if "datapoints" not in parsed:
        _reject("invalid_value",
                ["datapoints is required - the document is the whole type, and "
                 "datapoints left out are deleted (write [] for a type without any)"],
                "Read the type with get_type, edit it and pass it back whole.")
    raw_points = parsed.get("datapoints")
    if raw_points is None:
        raw_points = []
    if not isinstance(raw_points, list):
        _reject("invalid_value", ["datapoints must be a list"], "See get_type for the format.")
    if len(raw_points) > MAX_DATAPOINTS:
        _reject("limit_exceeded", [f"{len(raw_points)} datapoints (limit {MAX_DATAPOINTS})"],
                "Split the type: derive a second type for the rest.")
    defaults, problems = mr.parse_defaults(parsed.get("defaults"), level="type")
    if problems:
        _reject("invalid_value", problems, "Fix the defaults block.")

    stored = await snap.rows(TYPE_DATAPOINTS, asset_type_id=tid) if existing is not None else []
    stored_by_id = _index(stored, "datapoint_id")
    live_stored = {k: r for k, r in stored_by_id.items() if not r.get("deleted")}
    # Ancestors only exist through the parent written now.
    ancestor_dps = {}
    if parent_id is not None:
        chain_types = dict(types_by_id)
        chain_types[tid] = {**(existing or {}), "asset_type_id": tid,
                            "parent_type_id": parent_id, "deleted": False}
        ancestor_dps = await _ancestor_datapoints(snap, tid, chain_types)

    parsed_entries, problems = [], []
    for index, entry in enumerate(raw_points):
        result, entry_problems = mr.parse_entry(entry, level="type", defaults=defaults)
        label = (entry.get("id") or entry.get("name")) if isinstance(entry, dict) else None
        label = label or f"#{index + 1}"
        problems += [f"datapoint {label}: {p}" for p in entry_problems]
        if result is not None:
            parsed_entries.append(result)
    if problems:
        _reject("invalid_value", problems, "Fix every listed datapoint and retry.")

    # Ids: explicit, else the live datapoint of this type or an ancestor
    # with exactly this name, else a new id from the name.
    def by_name(rows):
        names = {}
        for dp_id, row in rows.items():
            names.setdefault((row.get("name") or "").strip(), []).append(dp_id)
        return names
    own_names, ancestor_names = by_name(live_stored), by_name(ancestor_dps)
    taken = set(live_stored) | set(ancestor_dps)
    used, generated_ids, desired = set(), {}, {}
    for result in parsed_entries:
        columns = result["columns"]
        dp_id = result["id"]
        name_value = (columns.get("name") or "").strip()
        if dp_id is None:
            if not name_value:
                problems.append("every datapoint needs a name or an id")
                continue
            for pool in (own_names, ancestor_names):
                candidates = [c for c in pool.get(name_value, []) if c not in used]
                if len(candidates) == 1:
                    dp_id = candidates[0]
                    break
            if dp_id is None:
                dp_id = mr.datapoint_id_from_name(name_value, taken | used)
                generated_ids[name_value] = dp_id
        elif dp_id not in stored_by_id and dp_id not in ancestor_dps \
                and not mr.is_new_datapoint_id(dp_id):
            problems.append(
                f"datapoint id {dp_id!r} is invalid: a new id must match "
                f"{mr.DATAPOINT_ID_PATTERN}")
            continue
        if dp_id in used:
            problems.append(f"datapoint id {dp_id!r} is given twice")
            continue
        used.add(dp_id)
        if mr.empty(columns.get("name")):
            inherited = ancestor_dps.get(dp_id)
            if inherited is None:
                columns["name"] = dp_id
        desired[dp_id] = columns
    if problems:
        _reject("invalid_value", problems, "Fix every listed datapoint and retry.")

    # The app's per-datapoint validation (a type has no connection).
    for dp_id, columns in desired.items():
        merged = mr.merge_datapoint(ancestor_dps.get(dp_id), mr.full_row(columns, "type"))
        context = {"level": "type", "datapoint_id": dp_id, "driver": None,
                   "connection": None, "asset_type_id": tid, "asset": None,
                   "merged": merged}
        value, hook_problems = await _hook_or_pass(
            cfg.validate_datapoint, mr.full_row(columns, "type"), context,
            what="datapoint validation")
        if hook_problems:
            problems += [f"datapoint {dp_id}: {p}" for p in hook_problems]
            continue
        desired[dp_id] = _datapoint_from_hook(value, "type", dp_id, problems)
        _, malformed = mr.datapoint_placeholders(dp_id, desired[dp_id])
        problems += malformed
        warnings += [f"datapoint {dp_id}: {w}" for w in
                     mr.suspicious_protocol_keys(desired[dp_id])]
    if problems:
        _reject("validation_error", problems,
                "Fix every listed problem and retry (dry_run first).")

    # The rows.
    type_row = {"asset_type_id": tid, "name": name,
                "description": description, "parent_type_id": parent_id}
    if preset is not None:
        type_row["preset"], type_row["preset_version"] = preset
    type_row = _stamp(type_row, actor)
    type_changes = None
    if live_existing is None:
        type_changes = {c: {"from": None, "to": type_row.get(c)}
                        for c in TYPE_COLUMNS + PRESET_COLUMNS if type_row.get(c) is not None}
    else:
        type_changes = mr.row_diff(type_row, live_existing,
                                   TYPE_COLUMNS + (PRESET_COLUMNS if preset else ()))
    writes = []
    if live_existing is None or type_changes:
        type_payload = _null_stale(dict(type_row), existing)
        writes.append((ASSET_TYPES, type_payload))

    added, changed, unchanged = [], [], 0
    columns = mr.row_columns("type")
    for dp_id, row in desired.items():
        current = live_stored.get(dp_id)
        if current is not None and not mr.row_diff(row, current, columns):
            unchanged += 1
            continue
        payload = _stamp({"asset_type_id": tid, "datapoint_id": dp_id, **row}, actor)
        writes.append((TYPE_DATAPOINTS, payload))
        (changed if current is not None else added).append(dp_id)
    removed = sorted(set(live_stored) - set(desired))
    for dp_id in removed:
        writes.append((TYPE_DATAPOINTS, _stamp(
            {"asset_type_id": tid, "datapoint_id": dp_id}, actor, deleted=True)))

    if live_existing is None and len(_live(types)) >= cfg.max_types and preset is None:
        _reject("limit_exceeded", [f"the project already has {len(_live(types))} types "
                                   f"(limit {cfg.max_types})"],
                "Delete unused types first.")
    if existing is not None and existing.get("deleted"):
        warnings.append(f"type {tid} was deleted before - writing it revives the id")
    if removed:
        warnings += await _users_of_removed(snap, tid, removed)
    warnings += await _type_param_warnings(snap, tid, desired, ancestor_dps)
    return {
        "id": tid, "created": live_existing is None, "existing": live_existing,
        "writes": writes, "type_changes": type_changes or {},
        "added": sorted(added), "changed": sorted(changed), "removed": removed,
        "unchanged": unchanged, "generated_ids": generated_ids,
        "warnings": warnings, "name": name,
    }


def _datapoint_from_hook(value, level, dp_id, problems):
    allowed = mr.row_columns(level)
    extra = sorted(k for k in value if k not in allowed and k != "datapoint_id")
    if extra:
        problems.append(f"datapoint {dp_id}: the app's datapoint validation returned "
                        f"unknown column(s) {', '.join(extra)}")
    row = {c: value.get(c) for c in allowed}
    if isinstance(row.get("protocol"), dict):
        row["protocol"] = mr.clean_protocol(row["protocol"])
    return row


async def _users_of_removed(snap, tid, removed):
    users = [a for a in _live(await snap.rows(ASSETS)) if str(a.get("asset_type_id")) == tid]
    if not users:
        return []
    return [f"{len(removed)} datapoint(s) leave the type ({', '.join(removed[:10])}); "
            f"the {len(users)} asset(s) of the type stop collecting them, readings stay"]


async def _type_param_warnings(snap, tid, desired, ancestor_dps, cap=25):
    """Address parameters the type's addresses need that its assets do not
    set. Approximate: an asset's own row may replace the address."""
    needed = {}
    for dp_id, row in {**ancestor_dps, **desired}.items():
        merged = mr.merge_datapoint(ancestor_dps.get(dp_id), row)
        names, _ = mr.datapoint_placeholders(dp_id, merged)
        for name in names:
            needed.setdefault(name, set()).add(dp_id)
    if not needed:
        return []
    warnings = []
    users = [a for a in _live(await snap.rows(ASSETS)) if str(a.get("asset_type_id")) == tid]
    for asset in users[:cap]:
        params, _ = mr.parse_address_params(asset.get("address_params"))
        missing = sorted(n for n in needed if (params or {}).get(n) is None)
        if missing:
            warnings.append(
                f"asset {asset.get('name')!r} does not set the address parameter(s) "
                f"{', '.join(missing)} - its list cannot be resolved until it does")
    return warnings


async def _put_type(store, cfg, document, asset_type_id, expected_tsp, dry_run,
                    actor, preset=None):
    snap = _Snapshot(store)
    plan = await _plan_type(store, cfg, snap, document, asset_type_id, actor, preset)
    if plan["existing"] is not None:
        _check_expected(expected_tsp, plan["existing"], "get_type")
    report = {
        "asset_type_id": plan["id"], "created": plan["created"],
        "type_changes": plan["type_changes"],
        "datapoints": {"added": plan["added"], "changed": plan["changed"],
                       "removed": plan["removed"], "unchanged": plan["unchanged"]},
    }
    if plan["generated_ids"]:
        report["generated_ids"] = plan["generated_ids"]
    if not plan["writes"]:
        return _finish(_ok("no_change", "The type already says exactly this - nothing "
                           "was written.", changed=False, **report),
                       warnings=plan["warnings"])
    if dry_run:
        return _finish(_ok("dry_run", "Valid - nothing was written. Show the user the "
                           "changes, then re-call with dry_run=false.",
                           changed=True, would_write=_preview(plan["writes"]), **report),
                       warnings=plan["warnings"])
    verb = "created" if plan["created"] else "changed"
    summary, failure = await _apply(
        store, actor, plan["writes"], f"{verb} asset type {plan['name']!r}",
        f"{verb} asset type '{plan['name']}'")
    if failure:
        return failure
    return _finish(_done(
        "applied",
        "Saved. Every gateway resolves the lists of the type's assets again; "
        "check an asset with get_asset in ~15 seconds.",
        summary, **report), warnings=plan["warnings"])


@_guarded
async def put_type(store, cfg, document=None, asset_type_id=None, expected_tsp=None,
                   dry_run=False, configured_by=None):
    dry_run = _bool_param(dry_run, "dry_run")
    actor = _actor(configured_by)
    return await _put_type(store, cfg, document, asset_type_id, expected_tsp,
                           dry_run, actor)


@_guarded
async def delete_type(store, cfg, asset_type_id=None, expected_tsp=None,
                      dry_run=False, configured_by=None):
    dry_run = _bool_param(dry_run, "dry_run")
    actor = _actor(configured_by)
    snap = _Snapshot(store)
    types = await snap.rows(ASSET_TYPES)
    existing = _find(types, "asset_type_id", asset_type_id, "asset type", "list_types")
    tid = str(existing.get("asset_type_id"))
    if existing.get("deleted"):
        return _ok("no_change", "The type is already deleted.", changed=False)
    if not mr.empty(existing.get("preset")):
        _reject("preset", [f"type {existing.get('name')!r} is part of the preset "
                           f"{existing.get('preset')!r} and cannot be deleted"],
                "Preset types stay; simply do not use it.")
    _check_expected(expected_tsp, existing, "get_type")
    children = [t for t in _live(types) if str(t.get("parent_type_id")) == tid]
    users = [a for a in _live(await snap.rows(ASSETS)) if str(a.get("asset_type_id")) == tid]
    problems = []
    if users:
        problems.append(f"{len(users)} asset(s) use the type: "
                        + ", ".join(sorted(a.get("name") or a.get("asset_id") for a in users)))
    if children:
        problems.append(f"{len(children)} type(s) derive from it: "
                        + ", ".join(sorted(t.get("name") or t.get("asset_type_id")
                                           for t in children)))
    if problems:
        _reject("in_use", problems,
                "Give those assets another type (update_asset asset_type_id) and "
                "re-parent or delete the derived types first.")
    dps = _live(await snap.rows(TYPE_DATAPOINTS, asset_type_id=tid))
    writes = [(ASSET_TYPES, _stamp({"asset_type_id": tid}, actor, deleted=True))]
    writes += [(TYPE_DATAPOINTS, _stamp({"asset_type_id": tid,
                                         "datapoint_id": dp.get("datapoint_id")},
                                        actor, deleted=True)) for dp in dps]
    previous = _type_document(existing, dps)
    if dry_run:
        return _ok("dry_run", f"Would delete type {existing.get('name')!r} and its "
                   f"{len(dps)} datapoint(s); nothing was written. Confirm with the "
                   "user, then re-call with dry_run=false.",
                   changed=True, previous_yaml=mr.dump_document(previous))
    summary, failure = await _apply(
        store, actor, writes, f"deleted asset type {existing.get('name')!r}",
        f"deleted asset type '{existing.get('name')}'")
    if failure:
        return failure
    return _done("deleted", "Deleted. To undo, pass previous_yaml to put_type.",
                 summary, asset_type_id=tid, previous_yaml=mr.dump_document(previous))


# ==========================================================================
# Assets
# ==========================================================================

def _asset_cycle(asset_id, parent_id, assets_by_id):
    seen, chain = {asset_id}, []
    current = parent_id
    while current:
        if current in seen:
            return f"parent {parent_id} would make a cycle: {' -> '.join(chain + [current])}"
        seen.add(current)
        chain.append(current)
        row = assets_by_id.get(current)
        if row is None or row.get("deleted"):
            break
        current = (row.get("parent_asset_id") or "").strip() or None
    return None


async def _resolve_refs(store, cfg, snap, candidate, asset_id, pending_connection=None,
                        check=("connection_id", "asset_type_id", "parent_asset_id")):
    """Validate the references of an asset candidate; returns (connection,
    type_row, warnings) and rewrites names given instead of ids."""
    warnings = []
    connection = type_row = None
    connections = list(await snap.rows(CONNECTIONS))
    if pending_connection is not None:
        connections.append(pending_connection)
    cid = candidate.get("connection_id")
    if not mr.empty(cid):
        if "connection_id" in check:
            found = _index(connections, "connection_id").get(str(cid).strip()) \
                or _index(connections, "connection_id").get(str(cid).strip().lower())
            if found is None:
                named = [c for c in _live(connections)
                         if (c.get("name") or "").strip() == str(cid).strip()
                         and _same_gateway(c.get("gateway_id"), store.device_key)]
                found = named[0] if len(named) == 1 else None
            if found is None or found.get("deleted"):
                _reject("not_found",
                        [f"connection {cid!r} "
                         + ("was deleted" if found is not None else "does not exist")],
                        "Name a live connection (list_connections), or create one first.")
            if not _on_this_gateway(store, found):
                _reject("other_gateway",
                        [f"connection {found.get('name')!r} belongs to gateway "
                         f"{found.get('gateway_id')}"],
                        "Call the asset tools with that gateway's device_key.")
            candidate["connection_id"] = found.get("connection_id")
            connection = found
        else:
            connection = _index(connections, "connection_id").get(str(cid))
    else:
        candidate["connection_id"] = None
    tid = candidate.get("asset_type_id")
    if not mr.empty(tid):
        types = await snap.rows(ASSET_TYPES)
        found = _index(types, "asset_type_id").get(str(tid).strip()) \
            or _index(types, "asset_type_id").get(str(tid).strip().lower())
        if found is None:
            named = [t for t in _live(types) if (t.get("name") or "").strip() == str(tid).strip()]
            found = named[0] if len(named) == 1 else None
        if "asset_type_id" in check and (found is None or found.get("deleted")):
            _reject("not_found",
                    [f"asset type {tid!r} "
                     + ("was deleted" if found is not None else "does not exist")],
                    "Name a live type (list_types), or leave asset_type_id out.")
        if found is not None:
            candidate["asset_type_id"] = found.get("asset_type_id")
        type_row = found
    else:
        candidate["asset_type_id"] = None
    parent = candidate.get("parent_asset_id")
    if not mr.empty(parent) and "parent_asset_id" in check:
        assets = await snap.rows(ASSETS)
        by_id = _index(assets, "asset_id")
        found = by_id.get(str(parent).strip()) or by_id.get(str(parent).strip().lower())
        if found is None:
            named = [a for a in _live(assets) if (a.get("name") or "").strip() == str(parent).strip()]
            found = named[0] if len(named) == 1 else None
        if found is not None and found.get("deleted"):
            _reject("not_found", [f"parent asset {parent!r} was deleted"],
                    "Name a live asset as parent, or leave parent_asset_id out.")
        if found is None:
            canonical, problem = mr.canonical_uuid(str(parent))
            if not cfg.foreign_parents or problem:
                _reject("not_found", [f"parent asset {parent!r} does not exist"],
                        "Name an existing asset as parent (list_assets), or leave "
                        "parent_asset_id out.")
            warnings.append(f"parent asset {canonical} is not an asset of this app - "
                            "assumed to be another collector's")
            candidate["parent_asset_id"] = canonical
        else:
            candidate["parent_asset_id"] = found.get("asset_id")
            if found.get("asset_id") == asset_id:
                _reject("cycle", ["an asset cannot be its own parent"],
                        "Choose another parent.")
            cycle = _asset_cycle(asset_id, found.get("asset_id"), by_id)
            if cycle:
                _reject("cycle", [cycle],
                        "Choose a parent that is not part of this asset.")
    elif mr.empty(parent):
        candidate["parent_asset_id"] = None
    return connection, type_row, warnings


def _coerce_asset(clean):
    problems = []
    if "enabled" in clean and clean["enabled"] is not None:
        flag, problem = _coerce_bool(clean["enabled"])
        if problem:
            problems.append(f"enabled: {problem}")
        else:
            clean["enabled"] = flag
    if "address_params" in clean:
        params, found = mr.parse_address_params(clean["address_params"])
        problems += found
        clean["address_params"] = params
    if "description" in clean and clean["description"] is not None \
            and not isinstance(clean["description"], str):
        clean["description"] = str(clean["description"])
    for column in ("asset_type_id", "parent_asset_id", "connection_id"):
        value = clean.get(column)
        if value is not None and not isinstance(value, str):
            problems.append(f"{column}: must be an id (text)")
    return problems


async def _asset_name_check(cfg, snap, name, own_id):
    assets = await snap.rows(ASSETS)
    clash = [a for a in _live(assets) if (a.get("name") or "").strip() == name
             and str(a.get("asset_id")) != str(own_id)]
    if clash:
        _reject("already_exists", [f"asset {name!r} already exists"],
                "Asset names are unique among the project's live assets (readings "
                "carry the name) - choose another name.",
                asset=strip_platform(clash[0]))
    return _similar_names(name, assets, "asset", "asset_id", own_id)


async def _type_rows(snap, type_row):
    """{datapoint_id: row} of the live datapoints of the asset's type (its
    own rows only; inheritance is resolved by the gateway later)."""
    if type_row is None or type_row.get("deleted"):
        return {}
    rows = await snap.rows(TYPE_DATAPOINTS, asset_type_id=type_row.get("asset_type_id"))
    return {str(r.get("datapoint_id")): r for r in _live(rows)}


def _parse_datapoint_list(datapoints, defaults):
    """(entries, defaults) from a list, a YAML/JSON text of a list or of a
    {defaults, datapoints} mapping, plus a separate defaults object."""
    if datapoints is None:
        return [], {}
    parsed = datapoints
    if isinstance(datapoints, str):
        parsed, problem = mr.parse_document(datapoints)
        if problem:
            _reject("invalid_value", [f"datapoints: {problem}"],
                    "Pass datapoints as a list of entries.")
    if isinstance(parsed, dict):
        unknown = sorted(k for k in parsed if k not in ("defaults", "datapoints"))
        if unknown:
            _reject("invalid_value", [f"datapoints: unknown key(s) {', '.join(unknown)}"],
                    "Pass a list, or a mapping with defaults and datapoints.")
        if parsed.get("defaults") is not None and defaults is not None:
            _reject("invalid_value", ["defaults is given twice"], "Pass defaults once.")
        defaults = parsed.get("defaults") if defaults is None else defaults
        parsed = parsed.get("datapoints") or []
    if not isinstance(parsed, list):
        _reject("invalid_value", ["datapoints must be a list of entries"],
                "Pass datapoints as a list.")
    if len(parsed) > MAX_DATAPOINTS:
        _reject("limit_exceeded", [f"{len(parsed)} datapoints (limit {MAX_DATAPOINTS})"],
                "Split the list.")
    if isinstance(defaults, str):
        defaults, problem = mr.parse_document(defaults)
        if problem:
            _reject("invalid_value", [f"defaults: {problem}"], "Pass defaults as an object.")
    block, problems = mr.parse_defaults(defaults, level="asset")
    if problems:
        _reject("invalid_value", problems, "Fix the defaults block.")
    return parsed, block


async def _plan_asset_datapoints(store, cfg, snap, asset, connection, type_row,
                                 entries, defaults, actor, replace, stored,
                                 new_asset=False):
    """The asset_datapoints writes for ``entries`` (see set_asset_datapoints).
    ``stored``: the asset's latest own rows {id: row}. Returns (writes,
    own_after, report, warnings)."""
    asset_id = asset["asset_id"]
    type_dps = await _type_rows(snap, type_row)
    resolved = {}
    if not new_asset:
        # The gateway's list holds the discovered datapoints too, which an
        # asset may rename like any other.
        resolved_rows, err = await store.read(RESOLVED, asset_id=asset_id)
        if err is None:
            resolved = {str(r.get("datapoint_id")): r for r in _live(resolved_rows)}
    live_own = {k: r for k, r in stored.items() if not r.get("deleted")}
    problems, warnings, parsed = [], [], []
    for index, entry in enumerate(entries):
        result, entry_problems = mr.parse_entry(entry, level="asset", defaults=defaults)
        label = (entry.get("id") or entry.get("name")) if isinstance(entry, dict) else None
        problems += [f"datapoint {label or '#' + str(index + 1)}: {p}" for p in entry_problems]
        if result is not None:
            parsed.append(result)
    if problems:
        _reject("invalid_value", problems, "Fix every listed datapoint and retry.")

    def names_of(rows):
        names = {}
        for dp_id, row in rows.items():
            names.setdefault((row.get("name") or "").strip(), []).append(dp_id)
        return names
    pools = [names_of(live_own), names_of(type_dps), names_of(resolved)]
    known = set(live_own) | set(type_dps) | set(resolved)
    used, generated_ids, desired, deletions = set(), {}, {}, []
    for result in parsed:
        columns, dp_id = result["columns"], result["id"]
        name_value = (columns.get("name") or "").strip()
        if dp_id is None:
            if not name_value:
                problems.append("every datapoint needs an id or a name")
                continue
            for pool in pools:
                candidates = [c for c in pool.get(name_value, []) if c not in used]
                if len(candidates) == 1:
                    dp_id = candidates[0]
                    break
            if dp_id is None:
                dp_id = mr.datapoint_id_from_name(name_value, known | used)
                generated_ids[name_value] = dp_id
        elif dp_id not in known and dp_id not in stored and not mr.is_new_datapoint_id(dp_id):
            problems.append(f"datapoint id {dp_id!r} is invalid: a new id must match "
                            f"{mr.DATAPOINT_ID_PATTERN}")
            continue
        if dp_id in used:
            problems.append(f"datapoint id {dp_id!r} is given twice")
            continue
        used.add(dp_id)
        if result["deleted"]:
            if dp_id in live_own:
                deletions.append(dp_id)
            elif dp_id in type_dps:
                warnings.append(f"datapoint {dp_id} comes from the type and has no own "
                                "row on this asset - nothing to remove (a type's "
                                "datapoint cannot be removed from one asset)")
            continue
        if dp_id not in type_dps and dp_id not in resolved and dp_id not in live_own \
                and mr.empty(columns.get("name")):
            problems.append(f"datapoint {dp_id}: a datapoint only this asset has needs a name")
            continue
        desired[dp_id] = columns
    if problems:
        _reject("invalid_value", problems, "Fix every listed datapoint and retry.")
    if replace:
        deletions += sorted(set(live_own) - set(desired) - set(deletions))

    # Rows after the write, for validation and the diff.
    own_after, rows_out = {k: dict(r) for k, r in live_own.items()}, {}
    for dp_id, columns in desired.items():
        current = live_own.get(dp_id)
        if replace or current is None:
            row = mr.full_row(columns, "asset")
        else:
            row = {c: current.get(c) for c in mr.row_columns("asset")}
            for column, value in columns.items():
                if column == "protocol" and value is not None:
                    merged = mr.json_object(current.get("protocol")) or {}
                    merged.update(value)
                    row["protocol"] = mr.clean_protocol(merged)
                else:
                    row[column] = value if column != "protocol" else None
        rows_out[dp_id] = row
        own_after[dp_id] = row
    for dp_id in deletions:
        own_after.pop(dp_id, None)

    driver = (connection or {}).get("driver")
    for dp_id, row in list(rows_out.items()):
        merged = mr.merge_datapoint(type_dps.get(dp_id) or resolved.get(dp_id), row)
        context = {"level": "asset", "datapoint_id": dp_id, "driver": driver,
                   "connection": strip_platform(connection) if connection else None,
                   "asset_type_id": asset.get("asset_type_id"),
                   "asset": dict(asset), "merged": merged}
        value, hook_problems = await _hook_or_pass(cfg.validate_datapoint, row, context,
                                                   what="datapoint validation")
        if hook_problems:
            problems += [f"datapoint {dp_id}: {p}" for p in hook_problems]
            continue
        rows_out[dp_id] = _datapoint_from_hook(value, "asset", dp_id, problems)
        own_after[dp_id] = rows_out[dp_id]
        warnings += [f"datapoint {dp_id}: {w}" for w in
                     mr.suspicious_protocol_keys(rows_out[dp_id])]
        if dp_id not in type_dps and dp_id not in resolved and \
                mr.empty(merged.get("address")):
            warnings.append(f"datapoint {dp_id} has no address - nothing reads it")
    if problems:
        _reject("validation_error", problems,
                "Fix every listed problem and retry (dry_run first).")

    writes, added, changed, unchanged = [], [], [], 0
    columns = mr.row_columns("asset")
    for dp_id, row in rows_out.items():
        current = live_own.get(dp_id)
        if current is not None and not mr.row_diff(row, current, columns):
            unchanged += 1
            continue
        if current is None or replace:
            payload = dict(row)
        else:
            payload = {c: row.get(c) for c in mr.row_diff(row, current, columns)}
        payload.update(asset_id=asset_id, datapoint_id=dp_id)
        writes.append((ASSET_DATAPOINTS, _stamp(payload, actor)))
        (changed if current is not None else added).append(dp_id)
    for dp_id in deletions:
        writes.append((ASSET_DATAPOINTS, _stamp({"asset_id": asset_id, "datapoint_id": dp_id},
                                                actor, deleted=True)))
    report = {"added": sorted(added), "changed": sorted(changed),
              "removed": sorted(deletions), "unchanged": unchanged}
    if generated_ids:
        report["generated_ids"] = generated_ids
    return writes, own_after, report, warnings, type_dps


def _check_params(asset, type_dps, own_after):
    """Reject when the asset's list (type rows with its own rows over them)
    needs an address parameter the asset does not set."""
    merged = {}
    for dp_id in set(type_dps) | set(own_after):
        merged[dp_id] = mr.merge_datapoint(type_dps.get(dp_id), own_after.get(dp_id))
    params, _ = mr.parse_address_params(asset.get("address_params"))
    problems = mr.check_address_params(merged, params or {})
    if problems:
        _reject("validation_error", problems,
                "Set the missing parameters in address_params (e.g. {\"db\": 11}), "
                "or fix the addresses.")


async def _plan_asset_create(store, cfg, snap, fields, asset_id, datapoints, defaults,
                             actor, pending_connection=None):
    fields = _object(fields, "fields")
    given = _one_id(asset_id, fields, "asset_id")
    assets = await snap.rows(ASSETS)
    aid, _ = _entity_id(given, "asset")
    existing = _index(assets, "asset_id").get(aid)
    if existing is not None and not existing.get("deleted"):
        _reject("already_exists", [f"asset {aid} already exists"],
                "Use update_asset to change it.", asset=strip_platform(existing))
    clean, ignored = _partition(fields, "asset_id", aid, ASSET_COLUMNS)
    name = _check_entity_name(cfg, clean.get("name"), "asset")
    clean["name"] = name
    problems = _coerce_asset(clean)
    if problems:
        raise _Reject(_finish(_rejected("invalid_value", problems, "Fix the listed values."),
                              ignored=ignored))
    problems = _secret_scan({k: v for k, v in clean.items() if k != "address_params"})
    if problems:
        raise _Reject(_finish(_rejected("secret_rejected", problems, SECRET_HINT),
                              ignored=ignored))
    warnings = await _asset_name_check(cfg, snap, name, aid)
    candidate = dict(ASSET_DEFAULTS)
    candidate.update(clean)
    candidate["asset_id"] = aid
    connection, type_row, ref_warnings = await _resolve_refs(
        store, cfg, snap, candidate, aid, pending_connection)
    warnings += ref_warnings
    if mr.empty(candidate.get("connection_id")):
        warnings.append("the asset has no connection - nothing collects it (an asset "
                        "that only groups its parts)")
    entries, block = _parse_datapoint_list(datapoints, defaults)
    asset_row = _stamp({c: candidate.get(c) for c in ASSET_COLUMNS} | {"asset_id": aid}, actor)
    asset_row = _null_stale(asset_row, existing)
    dp_writes, own_after, report, dp_warnings, type_dps = await _plan_asset_datapoints(
        store, cfg, snap, asset_row, connection, type_row, entries, block, actor,
        replace=True, stored={}, new_asset=True)
    warnings += dp_warnings
    _check_params(asset_row, type_dps, own_after)
    if not type_dps and not own_after and not mr.empty(candidate.get("connection_id")):
        warnings.append("the asset has no type and no datapoints yet - add them with "
                        "set_asset_datapoints, or give it a type")
    if len(_live(assets)) >= cfg.max_assets:
        _reject("limit_exceeded", [f"the project already has {len(_live(assets))} assets "
                                   f"(limit {cfg.max_assets})"],
                "Delete unused assets first.")
    if existing is not None:
        warnings.append(f"asset {aid} was deleted before - creating it revives the id")
    size = _row_size_problem(asset_row)
    if size:
        _reject("limit_exceeded", [size], "Reduce the configuration size.")
    return {"id": aid, "row": asset_row, "writes": [(ASSETS, asset_row)] + dp_writes,
            "datapoints": report, "warnings": warnings, "ignored": ignored,
            "name": name}


@_guarded
async def list_assets(store, cfg, connection_id=None, asset_type_id=None,
                      include_deleted=False):
    include_deleted = _bool_param(include_deleted, "include_deleted")
    snap = _Snapshot(store)
    assets = await snap.rows(ASSETS)
    connections = _index(await snap.rows(CONNECTIONS), "connection_id")
    types = _index(await snap.rows(ASSET_TYPES), "asset_type_id")
    warnings = []
    statuses = {}
    status_rows, err = await store.read(STATUS)
    if err is not None:
        warnings.append(f"asset status unavailable: {err}")
    for row in status_rows:
        statuses[str(row.get("asset_id"))] = row
    entries = []
    for row in assets:
        if row.get("deleted") and not include_deleted:
            continue
        if connection_id not in (None, "") and str(row.get("connection_id")) != str(connection_id):
            continue
        if asset_type_id not in (None, "") and str(row.get("asset_type_id")) != str(asset_type_id):
            continue
        entry = strip_platform(row)
        connection = connections.get(str(row.get("connection_id")))
        if connection is not None:
            entry["connection_name"] = connection.get("name")
            entry["gateway_id"] = connection.get("gateway_id")
        type_row = types.get(str(row.get("asset_type_id")))
        if type_row is not None:
            entry["type_name"] = type_row.get("name")
        status = statuses.get(str(row.get("asset_id")))
        entry["live_status"] = ({"status": status.get("status"), "detail": status.get("detail"),
                                 "resolve_detail": status.get("resolve_detail"),
                                 "since": status.get("tsp")}
                                if status and not status.get("deleted")
                                else {"status": "unknown"})
        entries.append(entry)
    entries.sort(key=lambda e: (bool(e.get("deleted")), e.get("name") or ""))
    hint = ("Fetch one asset with get_asset: its row, its own datapoint rows, the "
            "resolved list and its state." if entries else
            "No assets yet - create_asset_with_connection adds a machine and its "
            "connection in one step (dry_run first).")
    return _finish(_ok("ok", hint, count=len(entries), assets=entries), warnings=warnings)


@_guarded
async def get_asset(store, cfg, asset_id=None):
    snap = _Snapshot(store)
    row = _find(await snap.rows(ASSETS), "asset_id", asset_id, "asset", "list_assets")
    aid = str(row.get("asset_id"))
    if row.get("deleted"):
        return _ok("ok", "The asset was deleted; its readings stay. create_asset with "
                   "this asset_id revives it.",
                   found=True, deleted=True, asset=strip_platform(row))
    connection = _index(await snap.rows(CONNECTIONS), "connection_id").get(
        str(row.get("connection_id")))
    type_row = _index(await snap.rows(ASSET_TYPES), "asset_type_id").get(
        str(row.get("asset_type_id")))
    own = await snap.rows(ASSET_DATAPOINTS, asset_id=aid)
    own_live = sorted(_live(own), key=lambda r: str(r.get("datapoint_id")))
    warnings = []
    resolved, err = await store.read(RESOLVED, asset_id=aid)
    if err is not None:
        warnings.append(f"resolved datapoints unavailable: {err}")
    resolved = sorted(_live(resolved), key=lambda r: str(r.get("datapoint_id")))
    status_rows, err = await store.read(STATUS, asset_id=aid)
    if err is not None:
        warnings.append(f"asset status unavailable: {err}")
    status = next((s for s in status_rows if str(s.get("asset_id")) == aid), None)
    type_dps = await _type_rows(snap, type_row)
    merged = {dp: mr.merge_datapoint(type_dps.get(dp), next(
        (r for r in own_live if str(r.get("datapoint_id")) == dp), None))
        for dp in set(type_dps) | {str(r.get("datapoint_id")) for r in own_live}}
    params, _ = mr.parse_address_params(row.get("address_params"))
    checks = mr.check_address_params(merged, params or {})
    if type_row is not None and type_row.get("deleted"):
        checks.append(f"its type {type_row.get('name')!r} was deleted")
    if connection is not None and connection.get("deleted"):
        checks.append(f"its connection {connection.get('name')!r} was deleted")
    if not mr.empty(row.get("connection_id")) and connection is None:
        checks.append(f"its connection {row.get('connection_id')} does not exist")
    response = {
        "found": True,
        "asset": strip_platform(row),
        "connection": ({k: connection.get(k) for k in
                        ("connection_id", "name", "gateway_id", "enabled", "demo_mode",
                         "collect_interval", "deleted", *cfg.connection_columns)}
                       if connection is not None else None),
        "asset_type": ({k: type_row.get(k) for k in
                        ("asset_type_id", "name", "parent_type_id", "preset",
                         "preset_version", "deleted")}
                       if type_row is not None else None),
        "own_datapoints": [mr.row_to_entry(r, "asset") for r in own_live],
        "resolved_count": len(resolved),
        "resolved_datapoints": [strip_platform(r) for r in resolved[:RESOLVED_RETURN_CAP]],
        "live_status": ({k: status.get(k) for k in
                         ("status", "detail", "resolve_detail", "gateway_id", "tsp")}
                        if status is not None else {"status": "unknown"}),
        "_meta": _meta(row),
    }
    if len(resolved) > RESOLVED_RETURN_CAP:
        response["resolved_truncated"] = True
    if checks:
        response["checks"] = checks
    hint = ("To modify, call update_asset with ONLY the fields to change and "
            f"expected_tsp={row.get('tsp')!r}; change its datapoints with "
            "set_asset_datapoints.")
    state = (status or {}).get("status")
    if state == "offline":
        hint += " The asset is offline: detail holds the last error."
    if (status or {}).get("resolve_detail"):
        hint += " resolve_detail says why its last datapoint change was not applied."
    if connection is not None and not _on_this_gateway(store, connection):
        hint += (f" It is collected by gateway {connection.get('gateway_id')}: change "
                 "it through that gateway's tools.")
    return _finish(_ok("ok", hint, **response), warnings=warnings)


def _require_local(store, connection, noun_name):
    if connection is not None and not connection.get("deleted") \
            and not _on_this_gateway(store, connection):
        _reject("other_gateway",
                [f"{noun_name} is on connection {connection.get('name')!r} of gateway "
                 f"{connection.get('gateway_id')}"],
                "Call the asset tools with that gateway's device_key.")


@_guarded
async def create_asset(store, cfg, fields=None, asset_id=None, datapoints=None,
                       defaults=None, dry_run=False, configured_by=None):
    dry_run = _bool_param(dry_run, "dry_run")
    actor = _actor(configured_by)
    snap = _Snapshot(store)
    plan = await _plan_asset_create(store, cfg, snap, fields, asset_id, datapoints,
                                    defaults, actor)
    if dry_run:
        return _finish(_ok("dry_run", "Valid - nothing was written. Show this to the "
                           "user, then re-call with dry_run=false to apply.",
                           changed=True, asset_id=plan["id"], datapoints=plan["datapoints"],
                           would_write=_preview(plan["writes"])),
                       warnings=plan["warnings"], ignored=plan["ignored"])
    summary, failure = await _apply(store, actor, plan["writes"],
                                    f"created asset {plan['name']!r}",
                                    f"created asset '{plan['name']}'")
    if failure:
        return failure
    return _finish(_done("applied", "Created. Call get_asset in ~15 seconds: "
                         "live_status online means data is flowing.",
                         summary, created=True, asset_id=plan["id"], applied=plan["row"],
                         datapoints=plan["datapoints"]),
                   warnings=plan["warnings"], ignored=plan["ignored"])


@_guarded
async def update_asset(store, cfg, asset_id=None, changes=None, expected_tsp=None,
                       dry_run=False, configured_by=None):
    dry_run = _bool_param(dry_run, "dry_run")
    actor = _actor(configured_by)
    changes = _object(changes, "changes")
    if not changes:
        _reject("invalid_value", ["changes must contain at least one field"],
                "Pass ONLY the fields to change, e.g. {\"enabled\": false}.")
    snap = _Snapshot(store)
    existing = _find(await snap.rows(ASSETS), "asset_id", asset_id, "asset", "list_assets")
    aid = str(existing.get("asset_id"))
    if existing.get("deleted"):
        _reject("not_found", [f"asset {aid} was deleted"],
                "create_asset with this asset_id revives it.",
                previous=strip_platform(existing))
    connections = _index(await snap.rows(CONNECTIONS), "connection_id")
    _require_local(store, connections.get(str(existing.get("connection_id"))),
                   f"asset {existing.get('name')!r}")
    _check_expected(expected_tsp, existing, "get_asset")
    clean, ignored = _partition(changes, "asset_id", aid, ASSET_COLUMNS)
    if not clean:
        return _finish(_ok("no_change", "Every field you sent was a protected echo - "
                           "nothing to change.", changed=False), ignored=ignored)
    warnings = []
    if "name" in clean:
        clean["name"] = _check_entity_name(cfg, clean["name"], "asset")
        warnings += await _asset_name_check(cfg, snap, clean["name"], aid)
    problems = _coerce_asset(clean)
    if problems:
        raise _Reject(_finish(_rejected("invalid_value", problems, "Fix the listed values."),
                              ignored=ignored))
    problems = _secret_scan({k: v for k, v in clean.items() if k != "address_params"})
    if problems:
        raise _Reject(_finish(_rejected("secret_rejected", problems, SECRET_HINT),
                              ignored=ignored))
    candidate = {c: existing.get(c) for c in ASSET_COLUMNS}
    candidate.update(clean)
    check = tuple(c for c in ("connection_id", "asset_type_id", "parent_asset_id")
                  if c in clean)
    connection, type_row, ref_warnings = await _resolve_refs(
        store, cfg, snap, candidate, aid, check=check)
    warnings += ref_warnings
    if "connection_id" in clean and mr.empty(candidate.get("connection_id")):
        warnings.append("without a connection nothing collects the asset; its "
                        "gateway marks its resolved datapoints deleted")
    row = {c: candidate.get(c) for c in ASSET_COLUMNS}
    if "asset_type_id" in clean or "address_params" in clean:
        own = await snap.rows(ASSET_DATAPOINTS, asset_id=aid)
        own_live = {str(r.get("datapoint_id")): r for r in _live(own)}
        _check_params(row, await _type_rows(snap, type_row), own_live)
    changed = mr.row_diff(row, existing, ASSET_COLUMNS)
    if not changed:
        return _finish(_ok("no_change", "The asset is already configured this way - "
                           "nothing was written.", changed=False),
                       warnings=warnings, ignored=ignored)
    payload = _stamp({c: row.get(c) for c in changed} | {"asset_id": aid}, actor)
    if dry_run:
        return _finish(_ok("dry_run", "Valid - nothing was written. Show the user the "
                           "change, then re-call with dry_run=false.",
                           changed=True, changed_fields=changed,
                           would_write=_preview([(ASSETS, payload)])[0]["row"]),
                       warnings=warnings, ignored=ignored)
    name = row.get("name") or existing.get("name")
    text = ", ".join(f"{c} {v['from']!r} -> {v['to']!r}" for c, v in sorted(changed.items()))
    summary, failure = await _apply(store, actor, [(ASSETS, payload)],
                                    f"updated asset {name!r}: {text}",
                                    f"updated asset '{name}': {text}")
    if failure:
        return failure
    return _finish(_done("applied", "Updated. Verify with get_asset in ~15 seconds.",
                         summary, updated=True, asset_id=aid, changed_fields=changed,
                         previous=strip_platform(existing)),
                   warnings=warnings, ignored=ignored)


@_guarded
async def set_asset_datapoints(store, cfg, asset_id=None, datapoints=None, defaults=None,
                               replace=False, dry_run=False, configured_by=None):
    dry_run = _bool_param(dry_run, "dry_run")
    replace = _bool_param(replace, "replace")
    actor = _actor(configured_by)
    if datapoints is None:
        _reject("invalid_value", ["datapoints is required"],
                "Pass the datapoint entries to add or change.")
    snap = _Snapshot(store)
    existing = _find(await snap.rows(ASSETS), "asset_id", asset_id, "asset", "list_assets")
    aid = str(existing.get("asset_id"))
    if existing.get("deleted"):
        _reject("not_found", [f"asset {aid} was deleted"],
                "A deleted asset has no datapoints. create_asset revives it.")
    connection = _index(await snap.rows(CONNECTIONS), "connection_id").get(
        str(existing.get("connection_id")))
    _require_local(store, connection, f"asset {existing.get('name')!r}")
    type_row = _index(await snap.rows(ASSET_TYPES), "asset_type_id").get(
        str(existing.get("asset_type_id")))
    entries, block = _parse_datapoint_list(datapoints, defaults)
    stored = {str(r.get("datapoint_id")): r
              for r in await snap.rows(ASSET_DATAPOINTS, asset_id=aid)}
    writes, own_after, report, warnings, type_dps = await _plan_asset_datapoints(
        store, cfg, snap, dict(existing), connection, type_row, entries, block, actor,
        replace, stored)
    _check_params(existing, type_dps, own_after)
    if not writes:
        return _finish(_ok("no_change", "The asset's datapoints already say this - "
                           "nothing was written.", changed=False, asset_id=aid,
                           datapoints=report), warnings=warnings)
    if dry_run:
        return _finish(_ok("dry_run", "Valid - nothing was written. Show the user the "
                           "changes, then re-call with dry_run=false.",
                           changed=True, asset_id=aid, datapoints=report,
                           would_write=_preview(writes)), warnings=warnings)
    name = existing.get("name")
    summary, failure = await _apply(store, actor, writes,
                                    f"changed the datapoints of asset {name!r}",
                                    f"changed the datapoints of asset '{name}'")
    if failure:
        return failure
    return _finish(_done("applied", "Saved. The gateway resolves the asset's list "
                         "again; verify with get_asset in ~15 seconds.",
                         summary, asset_id=aid, datapoints=report), warnings=warnings)


@_guarded
async def delete_asset(store, cfg, asset_id=None, expected_tsp=None, dry_run=False,
                       configured_by=None):
    dry_run = _bool_param(dry_run, "dry_run")
    actor = _actor(configured_by)
    snap = _Snapshot(store)
    assets = await snap.rows(ASSETS)
    existing = _find(assets, "asset_id", asset_id, "asset", "list_assets")
    aid = str(existing.get("asset_id"))
    if existing.get("deleted"):
        return _ok("no_change", "The asset is already deleted.", changed=False)
    connection = _index(await snap.rows(CONNECTIONS), "connection_id").get(
        str(existing.get("connection_id")))
    _require_local(store, connection, f"asset {existing.get('name')!r}")
    _check_expected(expected_tsp, existing, "get_asset")
    children = [a for a in _live(assets) if str(a.get("parent_asset_id")) == aid]
    if children:
        _reject("in_use", [f"{len(children)} asset(s) are part of it: "
                           + ", ".join(sorted(a.get("name") or a.get("asset_id")
                                              for a in children))],
                "Delete those parts or give them another parent first.")
    own = _live(await snap.rows(ASSET_DATAPOINTS, asset_id=aid))
    writes = [(ASSETS, _stamp({"asset_id": aid}, actor, deleted=True))]
    writes += [(ASSET_DATAPOINTS, _stamp({"asset_id": aid,
                                          "datapoint_id": r.get("datapoint_id")},
                                         actor, deleted=True)) for r in own]
    previous = strip_platform(existing)
    previous_datapoints = [mr.row_to_entry(r, "asset") for r in own]
    if dry_run:
        return _ok("dry_run", f"Would delete asset {existing.get('name')!r} and its "
                   f"{len(own)} own datapoint row(s); its readings stay. Confirm with "
                   "the user, then re-call with dry_run=false.",
                   changed=True, previous=previous,
                   previous_datapoints=previous_datapoints)
    summary, failure = await _apply(store, actor, writes,
                                    f"deleted asset {existing.get('name')!r}",
                                    f"deleted asset '{existing.get('name')}'")
    if failure:
        return failure
    return _done("deleted", "Deleted: the gateway stops collecting it; its readings "
                 "stay and the name can be reused. To undo, call create_asset with "
                 "'previous' as fields, the same asset_id and previous_datapoints.",
                 summary, asset_id=aid, previous=previous,
                 previous_datapoints=previous_datapoints)


@_guarded
async def create_asset_with_connection(store, cfg, connection=None, asset=None,
                                       datapoints=None, defaults=None, dry_run=False,
                                       configured_by=None):
    """The common case "add this PLC as a machine": a connection and one
    asset on it, validated together before either is written."""
    dry_run = _bool_param(dry_run, "dry_run")
    actor = _actor(configured_by)
    connection_fields = _object(connection, "connection")
    asset_fields = _object(asset, "asset")
    snap = _Snapshot(store)
    try:
        conn_plan = await _plan_connection_create(store, cfg, snap, connection_fields,
                                                  None, actor)
    except _Reject as r:
        r.response["part"] = "connection"
        raise
    asset_fields.setdefault("name", conn_plan["row"]["name"])
    if asset_fields.get("connection_id") not in (None, "", conn_plan["id"]):
        _reject("invalid_value", ["asset.connection_id must be left out - the asset "
                                  "goes on the connection created here"],
                "Leave connection_id out of asset.", part="asset")
    asset_fields["connection_id"] = conn_plan["id"]
    try:
        asset_plan = await _plan_asset_create(store, cfg, snap, asset_fields, None,
                                              datapoints, defaults, actor,
                                              pending_connection=conn_plan["row"])
    except _Reject as r:
        r.response["part"] = "asset"
        raise
    writes = [(CONNECTIONS, conn_plan["row"])] + asset_plan["writes"]
    warnings = conn_plan["warnings"] + asset_plan["warnings"]
    ignored = conn_plan["ignored"] + asset_plan["ignored"]
    report = {"connection_id": conn_plan["id"], "asset_id": asset_plan["id"],
              "datapoints": asset_plan["datapoints"]}
    if dry_run:
        return _finish(_ok("dry_run", "Valid - nothing was written. Show this to the "
                           "user, then re-call with dry_run=false to apply.",
                           changed=True, would_write=_preview(writes), **report),
                       warnings=warnings, ignored=ignored)
    summary, failure = await _apply(
        store, actor, writes,
        f"created connection {conn_plan['row']['name']!r} with asset {asset_plan['name']!r}",
        f"created connection '{conn_plan['row']['name']}' with asset '{asset_plan['name']}'")
    if failure:
        failure["hint"] += (" If the connection landed, add the asset with create_asset "
                            f"and connection_id {conn_plan['id']}.")
        failure.update(report)
        return failure
    return _finish(_done("applied", "Created. Call get_asset in ~15 seconds: "
                         "live_status online means data is flowing.",
                         summary, created=True, **report,
                         applied={"connection": conn_plan["row"],
                                  "asset": asset_plan["row"]}),
                   warnings=warnings, ignored=ignored)


# ==========================================================================
# RPC handlers
# ==========================================================================

# operation -> (function, positional parameter order, mutating)
_OPERATIONS = {
    "list_connections": (list_connections, ("all_gateways", "include_deleted"), False),
    "get_connection": (get_connection, ("connection_id",), False),
    "create_connection": (create_connection,
                          ("fields", "connection_id", "dry_run", "configured_by"), True),
    "update_connection": (update_connection,
                          ("connection_id", "changes", "expected_tsp", "dry_run",
                           "configured_by"), True),
    "delete_connection": (delete_connection,
                          ("connection_id", "expected_tsp", "dry_run", "configured_by"), True),
    "list_types": (list_types, ("include_deleted",), False),
    "get_type": (get_type, ("asset_type_id",), False),
    "put_type": (put_type, ("document", "asset_type_id", "expected_tsp", "dry_run",
                            "configured_by"), True),
    "delete_type": (delete_type, ("asset_type_id", "expected_tsp", "dry_run",
                                  "configured_by"), True),
    "list_assets": (list_assets, ("connection_id", "asset_type_id", "include_deleted"), False),
    "get_asset": (get_asset, ("asset_id",), False),
    "create_asset": (create_asset, ("fields", "asset_id", "datapoints", "defaults",
                                    "dry_run", "configured_by"), True),
    "update_asset": (update_asset, ("asset_id", "changes", "expected_tsp", "dry_run",
                                    "configured_by"), True),
    "set_asset_datapoints": (set_asset_datapoints,
                             ("asset_id", "datapoints", "defaults", "replace", "dry_run",
                              "configured_by"), True),
    "delete_asset": (delete_asset, ("asset_id", "expected_tsp", "dry_run",
                                    "configured_by"), True),
    "create_asset_with_connection": (create_asset_with_connection,
                                     ("connection", "asset", "datapoints", "defaults",
                                      "dry_run", "configured_by"), True),
}


def model_handlers(store, cfg):
    """The WAMP endpoints of the asset-model tools, keyed by operation."""
    handlers = {}
    for op, (fn, positional, mutating) in _OPERATIONS.items():
        async def call(_fn=fn, **params):
            return await _fn(store, cfg, **params)
        handlers[op] = _rpc_wrap(call, positional, mutating, cfg.lock, store.notify)
    return handlers


async def write_preset_type(store, cfg, document, preset, preset_version,
                            dry_run=False, configured_by="preset"):
    """The seam for the app's own code: write a preset type (fixed id,
    ``preset`` and ``preset_version`` set). The RPC tools never write or
    change preset rows. Returns the put_type response."""
    try:
        if not isinstance(preset, str) or not preset.strip():
            _reject("invalid_value", ["preset must name the preset"], "Pass preset.")
        if preset_version is None or str(preset_version).strip() == "":
            _reject("invalid_value", ["preset_version is required"], "Pass preset_version.")
        if not isinstance(configured_by, str) or not configured_by:
            _reject("invalid_value", ["configured_by must be text"], "Pass configured_by.")
        parsed, problem = mr.parse_document(document)
        if problem or not isinstance(parsed, dict) or mr.empty(
                parsed.get("id") or parsed.get("asset_type_id")):
            _reject("invalid_value", [problem or "a preset type needs its fixed id"],
                    "Give the preset type its id.")
        parsed = {k: v for k, v in parsed.items() if k not in PRESET_COLUMNS}
        async with cfg.lock:
            return await _put_type(store, cfg, parsed, None, None, dry_run, configured_by,
                                   preset=(preset.strip(), str(preset_version).strip()))
    except _Reject as r:
        return r.response
