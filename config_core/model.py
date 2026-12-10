"""The asset-model tools: connections, asset types (as YAML documents) and
assets with their own datapoint rows (collector_core >= 4.0 tables).

Same envelope, never-raise wrapping, dry runs, no-change skips, read-back
verification, secret hygiene and toasts as the ``assets`` tools in
``handlers.py``; what differs is the data model:

* Entities are keyed by generated ids (UUIDs) and a name is a label. The
  tools generate the id when the caller gives none; a datapoint gets a short
  readable id made from its name (``model_rows.datapoint_id_from_name``).
* Types and assets belong to the project, connections to a gateway. A tool
  call is addressed to one gateway (``device_key``) and runs there. A
  connection is created on the gateway the call runs on; it is changed and
  deleted through any gateway, and so are the assets on it, because the
  call can only run on a gateway that is online and the connection's own may
  not be. The connection keeps its ``gateway_id``, and that gateway applies
  the change when it is online, as it applies a row a board form saved. The
  response then carries ``applies_elsewhere``: which gateway applies the
  change, by its device key and by the name users know it by
  (``gateway_registry``, ``_named``), and what this call could not check
  for it (``_elsewhere``). The toast names that gateway by its name.
* ``configured_by`` is stamped on every row: "agent" by default, "board"
  when a board widget calls the tool with ``configured_by: "board"``.

Every operation either rejects before writing anything (validation runs
over everything first, also for the combined "connection and asset" call)
or writes its rows in order and reports what landed.
"""

import asyncio
import difflib
import hashlib
import json
import re

from . import model_rows as mr
from . import stored_files as sf
from . import typefiles as tf
from .collector import _coerce_core
from .documents import (
    MAX_DATAPOINTS,
    TYPE_DOCUMENT_KEYS,
    assign_datapoint_ids,
    check_rows_async,
    datapoint_context,
    document_key_problems,
    parse_entries,
    read_document,
    row_from_hook,
    type_name_problem,
)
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
    READ_LIMIT,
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
    "name", "asset_type_id", "connection_id",
    "address_params", "description", "enabled",
)
ASSET_DEFAULTS = {"enabled": True}
TYPE_COLUMNS = ("name", "description")
PRESET_COLUMNS = ("preset", "preset_version")
ACTORS = ("agent", "board")
# How a user starts from a preset type (or any type): a copy, not a type
# derived from it (copy_type).
COPY_HINT = ("Copy it with copy_type under a new name (the copy is a type of its own, "
             "with its own id and datapoint rows), then change the copy with put_type.")
ACTOR_LABELS = {"agent": "AI assistant", "board": "A board form"}

RESOLVED_RETURN_CAP = 500      # resolved rows in a get_asset response
_PRESET_ID = re.compile(r"^[^\s]{1,100}$")

# What a type document may say at its top level.
_DOCUMENT_KEYS = TYPE_DOCUMENT_KEYS

# The check of the datapoints an asset collects but a call does not write
# (inherited from its type, or its stored rows when its connection changes):
# at most this many hook calls per tool call; past it the rest is left to
# the gateway, with a warning.
LIST_CHECK_LIMIT = 20000
# Rows of many entities are read one entity at a time up to this many
# entities, past it in one read of the whole table.
PER_ENTITY_READS = 10
# Lines of a refusal that lists the datapoints a change would break.
FAILURE_LINES = 20
FAILING_ASSETS_CAP = 100


class ModelConfig:
    """Per-registration settings of the asset-model tools (internal)."""

    def __init__(self, connection_columns=(), validate_connection=None,
                 validate_datapoint=None, secret_columns=(),
                 name_pattern=ASSET_NAME_PATTERN, max_connections=200,
                 max_assets=1000, max_types=500, bundled_presets=None,
                 import_namespaces=(), export_namespace=None,
                 address_params_as_text=False):
        self.bundled_presets = bundled_presets
        # 3.6: store an asset's address_params as the text users type on the
        # board (db=11, unit=3) instead of a JSON object; both are read.
        self.address_params_as_text = bool(address_params_as_text)
        # 3.4: the file namespaces import_type may read a stored type file
        # from (none: a stored file is refused), and the one export_type_file
        # stores an exported file in (None: no such tool).
        if isinstance(import_namespaces, str):
            import_namespaces = (import_namespaces,)
        self.import_namespaces = tuple(n for n in (import_namespaces or ()) if n)
        self.export_namespace = export_namespace or None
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
        self.lock = asyncio.Lock()

    def bundled(self):
        """(names, ids) of the presets the app ships, lower-cased: what an
        imported file may not claim (the app would write it back at its next
        start)."""
        source = self.bundled_presets
        items = source() if callable(source) else (source or ())
        names, ids = set(), set()
        for item in items:
            if isinstance(item, dict):
                name, tid = item.get("preset"), item.get("asset_type_id")
            else:
                name, tid = item
            if not mr.empty(name):
                names.add(str(name).strip().lower())
            if not mr.empty(tid):
                ids.add(str(tid).strip().lower())
        return names, ids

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
        self._gateway_names = None

    async def gateway_names(self):
        """``{device key: name}`` of the gateways as they registered
        (``gateway_registry``: the row a gateway writes at its start; live
        rows with a name). Read once, and only to say a gateway's name to
        users: a failed or empty read gives ``{}`` and never fails a tool,
        the texts then name the gateway by its device key."""
        if self._gateway_names is None:
            names = {}
            try:
                rows, err = await self.store.read(GATEWAYS)
                if err is None:
                    latest = {}
                    for row in sorted(rows, key=lambda r: str(r.get("tsp") or "")):
                        key = _gateway_key(row.get("gateway_id"))
                        if key is not None:
                            latest[key] = row
                    for key, row in latest.items():
                        name = row.get("gateway_name")
                        if not row.get("deleted") and isinstance(name, str) and name.strip():
                            names[key] = name.strip()[:GATEWAY_NAME_SHOWN]
            except Exception as e:
                print(f"config_core: gateway names not read ({type(e).__name__})")
                names = {}
            self._gateway_names = names
        return self._gateway_names

    async def rows(self, table, **equals):
        key = (table, tuple(sorted(equals.items())))
        if key not in self._cache:
            rows, err = await self.store.read(table, **equals)
            if err is not None:
                raise _Reject(_link_failed(err))
            self._cache[key] = rows
        return self._cache[key]

    async def rows_by(self, table, column, ids):
        """({id: rows}, complete) of the rows of several entities: one read
        per entity up to PER_ENTITY_READS of them, else one read of the
        whole table. ``complete`` is False when that read may have been cut
        at the read limit (then some entity's rows may be missing)."""
        ids = sorted({str(i) for i in ids if not mr.empty(i)})
        missing = [i for i in ids if (table, ((column, i),)) not in self._cache]
        complete = True
        if len(missing) > PER_ENTITY_READS:
            rows = await self.rows(table)
            complete = len(rows) < READ_LIMIT
            grouped = {}
            for row in rows:
                grouped.setdefault(str(row.get(column)), []).append(row)
            for i in missing:
                self._cache[(table, ((column, i),))] = grouped.get(i, [])
        return {i: await self.rows(table, **{column: i}) for i in ids}, complete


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
    if len(named) > 1:
        _ambiguous(noun, column, ref, named)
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


def _check_entity_name(cfg, name, noun, keep=None):
    """The name stripped, or a rejection. ``keep`` is the name the row has
    (or had, when a deleted id is revived): it stays valid although it may
    not match the pattern -- rows the gateway migrated carry the old names."""
    if not isinstance(name, str) or not name.strip():
        _reject("invalid_name", [f"the {noun} needs a name"],
                f"{noun.capitalize()} names must match {cfg.name_pattern.pattern}.")
    name = name.strip()
    if isinstance(keep, str) and name == keep.strip():
        return name
    if not cfg.name_pattern.fullmatch(name):
        _reject("invalid_name",
                [f"name {name!r} is invalid: it must match {cfg.name_pattern.pattern}"],
                f"{noun.capitalize()} names must match {cfg.name_pattern.pattern}.")
    return name


def _check_type_name(name):
    name, problem = type_name_problem(name)
    if problem:
        _reject("invalid_name", [problem],
                "Give the type a name (one line, at most 100 characters)."
                if name is None and "needs a name" in problem else "Shorten the name.")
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


def _entity_id(given, noun, preset=False, stored=()):
    """(id, generated): a caller's id (a UUID; a preset's fixed id may be
    any text without spaces) or a new UUID. An id in ``stored`` (rows that
    exist, deleted ones included) is taken as it is, whatever its shape:
    reviving a row the migration wrote keeps its id."""
    if given is None or given == "":
        return mr.new_id(), True
    if isinstance(given, str) and given.strip() in stored:
        return given.strip(), False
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


# ------------------------------------------- a connection of another gateway

def _gateway_key(value):
    """A ``gateway_id`` as the device key it is, or None for none."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _gateway_label(connection):
    key = _gateway_key((connection or {}).get("gateway_id"))
    return f"gateway {key}" if key is not None else "no gateway"


# The table the gateways register in (collector_core; key gateway_id, with
# gateway_name and deleted), and how much of a name a text shows.
GATEWAYS = "gateway_registry"
GATEWAY_NAME_SHOWN = 80


def _said(key, name):
    """A gateway as a text for the assistant names it: by the name users
    know it by, with its device key (which a call is addressed with) in
    brackets; by the key alone when it has no name."""
    return f"gateway '{name}' ({key})" if name else f"gateway {key}"


async def _gateway_said(snap, connection):
    """``_gateway_label`` with the gateway's name: "gateway 'Hall 2 PC'
    (12)", "gateway 12" when the registry has no name for it, "no
    gateway"."""
    key = _gateway_key((connection or {}).get("gateway_id"))
    if key is None:
        return "no gateway"
    return _said(key, (await snap.gateway_names()).get(key))


async def _named(snap, elsewhere):
    """``elsewhere`` (see ``_elsewhere``) with ``gateways``: the gateways of
    ``gateway_ids`` with their names, ``[{"gateway_id", "name"}]`` (name
    None when the registry has none). The hint and the toast say the name."""
    if not elsewhere:
        return elsewhere
    names = await snap.gateway_names()
    return {"gateway_ids": elsewhere["gateway_ids"],
            "gateways": [{"gateway_id": key, "name": names.get(key)}
                         for key in elsewhere["gateway_ids"]],
            **{k: v for k, v in elsewhere.items() if k != "gateway_ids"}}


def _is_elsewhere(store, connection):
    """Whether ``connection`` is a live connection that another gateway than
    the one this call runs on applies (or none: a row that names no gateway).
    Not for a missing or deleted connection: nothing collects through it."""
    return connection is not None and not connection.get("deleted") \
        and not _on_this_gateway(store, connection)


# What a call cannot check for a connection of another gateway, in the
# sentences the response lists under ``not_checked``.
def _unchecked_reach(connection):
    gateway = _gateway_names([connection])
    return (f"whether {gateway} reaches the device with these settings: nothing was "
            "probed, and a probe or scan through another gateway says nothing about "
            f"the network and hardware of {gateway}")


def _unchecked_version(store, connection):
    return (f"the app version on {_gateway_names([connection])}: the settings were "
            f"checked with the rules of the version on gateway {store.device_key}")


def _unchecked_result(connections):
    several = len(_gateway_keys(connections)) > 1
    return (f"the result: live_status and resolved_datapoints are written by "
            f"{_gateway_names(connections)} and stay as they are until "
            f"{'they are' if several else 'it is'} online, so get_asset cannot confirm "
            "the change now")


def _gateway_keys(connections):
    return sorted({k for k in (_gateway_key((c or {}).get("gateway_id"))
                               for c in connections) if k is not None})


def _gateway_names(connections):
    """"gateway 12" or "gateways 12 and 14" of the connections' gateways
    ("its gateway" when none names one)."""
    keys = _gateway_keys(connections)
    if not keys:
        return "its gateway"
    if len(keys) == 1:
        return f"gateway {keys[0]}"
    return "gateways " + ", ".join(str(k) for k in keys[:-1]) + f" and {keys[-1]}"


def _elsewhere(store, connections, subject, effect, not_checked=(), dry_run=False):
    """The ``applies_elsewhere`` field of a change made for a connection of
    another gateway, or None when ``connections`` (the connections the
    change concerns that are not this gateway's, see ``_is_elsewhere``) is
    empty.

    ``subject`` says whose the change is ("connection 'PLC 9' belongs to
    gateway 12"), ``effect`` what the gateway does with it, as a clause
    ("gateway 12 closes the connection"). The field: ``gateway_ids`` (who
    applies the change), ``called_on`` (the gateway this call ran on),
    ``note`` (both, in sentences) and ``not_checked`` (what this call could
    not check for those gateways, in sentences). No gateway knows whether
    another one is online, so the note does not say that the change waits:
    it says who applies it, and when."""
    connections = [c for c in connections if c is not None]
    if not connections:
        return None
    keys = _gateway_keys(connections)
    if keys:
        applies = (f"{effect}{', each' if len(keys) > 1 else ''} when it is online "
                   "(no gateway can tell whether another one is)")
    else:
        applies = ("nothing applies it until the connection names a gateway (the "
                   "board's connection form sets it)")
    note = (f"{subject[:1].upper()}{subject[1:]}, and this call "
            f"{'runs' if dry_run else 'ran'} on gateway {store.device_key}. "
            f"{'Applied, the change is' if dry_run else 'The change is'} saved in the "
            f"table: {applies}.")
    return {"gateway_ids": keys, "called_on": store.device_key, "note": note,
            "not_checked": [str(item) for item in not_checked]}


def _elsewhere_hint(lead, elsewhere):
    """A response's hint for a change another gateway applies: ``lead``,
    the note, what was not checked, and what to tell the user (the gateway
    by its name, its device key in brackets)."""
    hint = f"{lead} {elsewhere['note']}"
    if elsewhere["not_checked"]:
        hint += " Not checked: " + "; ".join(elsewhere["not_checked"]) + "."
    gateways = _elsewhere_gateways(elsewhere)
    if len(gateways) == 1:
        hint += (f" Tell the user that {_said(*gateways[0])} applies the change when "
                 "it is online.")
    elif gateways:
        hint += (" Tell the user that gateways "
                 + " and ".join(f"'{name}' ({key})" if name else str(key)
                                for key, name in gateways)
                 + " apply the change when they are online.")
    return hint


def _elsewhere_gateways(elsewhere):
    """``[(device key, name or None)]`` of the gateways that apply the
    change."""
    named = {g.get("gateway_id"): g.get("name")
             for g in (elsewhere or {}).get("gateways") or []}
    return [(key, named.get(key)) for key in (elsewhere or {}).get("gateway_ids") or []]


def _elsewhere_toast(elsewhere):
    """The sentence a toast about such a change ends with. Users read it:
    it names the gateway as they know it, by its name, and by its device
    key only when it has none."""
    gateways = [f"'{name}'" if name else str(key)
                for key, name in _elsewhere_gateways(elsewhere)]
    if not gateways:
        return ""
    if len(gateways) == 1:
        return f" Gateway {gateways[0]} applies it when it is online."
    return " Gateways " + " and ".join(gateways) + " apply it when they are online."


def _ambiguous(noun, column, ref, rows):
    """Reject a name several live rows have: the caller passes the id."""
    matches = []
    for row in rows:
        entry = {column: row.get(column), "name": row.get("name")}
        if "gateway_id" in row:
            entry["gateway_id"] = row.get("gateway_id")
        matches.append(entry)
    where = ""
    gateways = sorted({str(m["gateway_id"]) for m in matches if m.get("gateway_id") is not None})
    if gateways:
        where = f" (on gateway{'s' if len(gateways) > 1 else ''} {', '.join(gateways)})"
    _reject("invalid_value",
            [f"{len(matches)} {noun}s are named {ref!r}{where}"],
            f"Pass the {column} of the one you mean (see matches).",
            matches=matches)


# ------------------------------------------------- the lists assets collect

async def _type_datapoints(snap, type_row):
    """{datapoint_id: row} of what an asset of the type collects from it:
    the live datapoint rows of the type, in the merged form (the datapoint
    columns). {} without a type or for a deleted one (the gateway cannot
    resolve such an asset). One read of asset_type_datapoints."""
    if type_row is None or type_row.get("deleted"):
        return {}
    rows = await snap.rows(TYPE_DATAPOINTS, asset_type_id=str(type_row.get("asset_type_id")))
    return {str(r.get("datapoint_id")): mr.merge_datapoint(None, r) for r in _live(rows)}


def _asset_list(type_dps, own_rows):
    """{datapoint_id: (datapoint, merged, inherited)} of what an asset
    collects: the type's datapoints with the asset's own row merged over
    them (inherited), then the datapoints only the asset has.
    Discovered datapoints are the device's own and are not checked."""
    found = {}
    for datapoint_id in set(type_dps) | set(own_rows):
        own = own_rows.get(datapoint_id)
        merged = mr.merge_datapoint(type_dps.get(datapoint_id), own)
        datapoint = dict(merged)
        datapoint["change_detection"] = (own or {}).get("change_detection")
        found[datapoint_id] = (datapoint, merged, datapoint_id in type_dps)
    return found


def _list_case(asset, connection, items, before_asset=None, before_connection=None,
               before_items=None):
    """One asset whose list a call checks: ``items`` the datapoints to check
    as they will be, ``before_items`` as they are (None: nothing to compare
    with, every failure is new)."""
    return {"asset": asset, "connection": connection, "items": items,
            "before_asset": before_asset, "before_connection": before_connection,
            "before_items": before_items}


async def _judge_lists(cfg, cases):
    """Run the app's datapoint hook over the datapoints the assets collect.

    Only what a change BREAKS counts: a datapoint that fails now and passed
    before (or did not exist, or the asset had no connection) is a new
    failure; one that failed before as well is an old failure, reported
    but never refused, so a type or an asset that is already broken can be
    fixed step by step. The check before is only run for a datapoint that
    fails now. Returns ``(new, old, truncated)``, the failures as
    ``(asset, datapoint_id, problems)``."""
    new, old, calls, truncated = [], [], 0, False
    if cfg.validate_datapoint is None:
        return new, old, truncated
    for case in cases:
        connection = case["connection"]
        if connection is None or connection.get("deleted"):
            continue        # nothing collects the asset
        asset = case["asset"]
        for datapoint_id in sorted(case["items"]):
            if calls >= LIST_CHECK_LIMIT:
                truncated = True
                break
            datapoint, merged, inherited = case["items"][datapoint_id]
            context = datapoint_context(
                "asset", datapoint_id, merged, asset_type_id=asset.get("asset_type_id"),
                asset=dict(asset), connection=strip_platform(connection),
                inherited=inherited)
            calls += 1
            _, problems = await _hook_or_pass(cfg.validate_datapoint, datapoint, context,
                                              what="datapoint validation")
            if not problems:
                continue
            before = (case["before_items"] or {}).get(datapoint_id)
            before_connection = case["before_connection"]
            if before is not None and before_connection is not None \
                    and not before_connection.get("deleted"):
                b_datapoint, b_merged, b_inherited = before
                b_asset = case["before_asset"]
                b_context = datapoint_context(
                    "asset", datapoint_id, b_merged,
                    asset_type_id=b_asset.get("asset_type_id"), asset=dict(b_asset),
                    connection=strip_platform(before_connection), inherited=b_inherited)
                calls += 1
                _, b_problems = await _hook_or_pass(cfg.validate_datapoint, b_datapoint,
                                                    b_context, what="datapoint validation")
                if b_problems:
                    old.append((asset, datapoint_id, problems))
                    continue
            new.append((asset, datapoint_id, problems))
        if truncated:
            break
    return new, old, truncated


def _asset_label(asset):
    return repr(asset.get("name") or asset.get("asset_id"))


def _failure_lines(failures, cap=FAILURE_LINES):
    """One line per problem of the first asset a datapoint fails on, the
    other assets it fails on named in the same line: a change that breaks
    one datapoint on 40 assets reads as one line, not 40."""
    by_datapoint = {}
    for asset, datapoint_id, problems in failures:
        by_datapoint.setdefault(datapoint_id, []).append((asset, problems))
    lines = []
    for datapoint_id in sorted(by_datapoint):
        entries = by_datapoint[datapoint_id]
        asset, problems = entries[0]
        for problem in problems:
            lines.append(f"datapoint {datapoint_id} on asset {_asset_label(asset)}: {problem}")
        others = [_asset_label(a) for a, _ in entries[1:]]
        if others:
            shown = ", ".join(others[:5]) + (f" and {len(others) - 5} more"
                                             if len(others) > 5 else "")
            lines[-1] += f" (it fails on {len(others)} more asset(s) too: {shown})"
    if len(lines) > cap:
        rest = len(lines) - cap
        lines = lines[:cap] + [f"... and {rest} more problem(s) - see failing_assets"]
    return lines


def _failing_assets(failures):
    assets = {}
    for asset, datapoint_id, _ in failures:
        key = str(asset.get("asset_id"))
        entry = assets.setdefault(key, {"asset_id": asset.get("asset_id"),
                                        "name": asset.get("name"), "datapoints": []})
        entry["datapoints"].append(datapoint_id)
    listed = sorted(assets.values(), key=lambda a: str(a["name"] or ""))
    return listed[:FAILING_ASSETS_CAP]


def _list_verdict(new, old, truncated, certain=True, what="this change", **extra):
    """Reject on new failures (unless the rows read may be incomplete:
    then they are warnings); return the warnings otherwise. ``extra`` goes
    into the refusal (put_type adds what the change reaches)."""
    warnings = []
    if new and certain:
        assets = {str(a.get("asset_id")) for a, _, _ in new}
        _reject("validation_error", _failure_lines(new),
                f"{what.capitalize()} would break {len(new)} datapoint(s) on "
                f"{len(assets)} asset(s), checked as the gateway will read them (the "
                "type's datapoints with each asset's own rows over them, its address "
                "parameters and its connection). Fix the datapoint, override it on "
                "those assets (set_asset_datapoints), or move the assets to a "
                "connection that fits. Problems that existed before are warnings "
                "and do not block a change.",
                failing_assets=_failing_assets(new), **extra)
    if new:
        warnings.append(
            f"{len(new)} datapoint(s) the assets collect would fail the app's check "
            "(not refused: not every asset's rows could be read): "
            + "; ".join(_failure_lines(new, cap=3)))
    if old:
        assets = {str(a.get("asset_id")) for a, _, _ in old}
        warnings.append(
            f"{len(old)} datapoint(s) on {len(assets)} asset(s) failed the app's check "
            f"before {what} and still do (not refused, so they can be fixed one by "
            "one): " + "; ".join(_failure_lines(old, cap=3)))
    if truncated:
        warnings.append(
            f"the check of the assets' datapoints stopped after {LIST_CHECK_LIMIT} "
            "datapoints; the gateway reports the rest when it resolves the lists")
    return warnings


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


async def _apply(store, actor, writes, what, user_what, elsewhere=None):
    """Append ``writes`` (a list of ``(table, payload)``) in order and read
    them back. Returns ``(summary, failure_response)``; a failed append
    stops there and the response lists what landed before it. ``elsewhere``
    (see ``_elsewhere``): the change is another gateway's to apply, and the
    toast says so."""
    written = []
    for table, payload in writes:
        acked, err = await store.append(table, payload)
        if not acked:
            await store.notify(
                f"{what} failed: {err}", level="warn",
                user_message=(
                    f"{ACTOR_LABELS.get(actor, 'The app')} could not {user_what} - platform "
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
        later = _elsewhere_toast(elsewhere)
        await store.notify(f"agent {what}" + (f" ({later.strip()[:-1]})" if later else ""),
                           level="info",
                           user_message=f"AI assistant {user_what}."[:500 - len(later)] + later)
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


async def _connection_name_check(store, cfg, snap, name, own_id, gateway):
    """A connection's name is unique among the live connections of its own
    gateway: ``gateway``, the device key of the gateway the connection
    belongs to (the one this call runs on for a new connection; None for a
    row that names no gateway, which clashes with none). The same name on
    another gateway is a warning."""
    here = "this gateway" if gateway == store.device_key else f"gateway {gateway}"
    rows = await snap.rows(CONNECTIONS)
    clash = [
        r for r in _live(rows)
        if (r.get("name") or "").strip() == name
        and _same_gateway(r.get("gateway_id"), gateway)
        and str(r.get("connection_id")) != str(own_id)
    ]
    if clash:
        _reject("already_exists",
                [f"connection {name!r} already exists on {here}"],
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
                _same_gateway(row.get("gateway_id"), gateway):
            warnings.append(f"a similarly named connection {other!r} already exists")
    return warnings


_THIS_GATEWAY = object()


def _restamp_connection(cfg, store, config, connection_id, actor, candidate,
                        gateway_id=_THIS_GATEWAY):
    """The row to write from what the app's hook returned: the allowed
    columns only (a stored column nobody declared is left alone), the key
    and the gateway forced, configured_by and tsp stamped. The gateway is
    the one this call runs on for a new connection, and ``gateway_id``, the
    stored one, for a connection that exists: a change never moves a
    connection. A column the hook ADDED that is not allowed is an app bug."""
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
    row["gateway_id"] = store.device_key if gateway_id is _THIS_GATEWAY else gateway_id
    return _stamp(row, actor)


async def _plan_connection_create(store, cfg, snap, fields, connection_id, actor):
    fields = _object(fields, "fields")
    given = _one_id(connection_id, fields, "connection_id")
    rows = await snap.rows(CONNECTIONS)
    cid, _ = _entity_id(given, "connection", stored=_index(rows, "connection_id"))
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
    name = _check_entity_name(cfg, clean.get("name"), "connection",
                              keep=(existing or {}).get("name"))
    clean["name"] = name
    warnings = await _connection_name_check(store, cfg, snap, name, cid, store.device_key)
    if existing is not None:
        warnings.append(f"connection {cid} was deleted before - creating it revives the id")
        if not _on_this_gateway(store, existing):
            warnings.append(
                f"it was a connection of {_gateway_label(existing)} and is created on "
                f"gateway {store.device_key}, the gateway this call runs on")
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
        hint += (f" It belongs to {await _gateway_said(snap, row)}: call update_connection or "
                 "delete_connection with that gateway's device_key. When that gateway "
                 "does not answer, call them with this one's: the change is saved and "
                 "that gateway applies it when it is online.")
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


async def _connection_change_check(cfg, snap, existing, row):
    """The app's columns of a connection change (its driver, its unit, ...)
    while assets are on it: check what those assets collect with the
    connection as it will be. Reads: asset_instances and asset_types once,
    the datapoint rows of the assets' types and the assets' own rows (one
    read per entity up to PER_ENTITY_READS, else one per table)."""
    if cfg.validate_datapoint is None:
        return []
    cid = str(existing.get("connection_id"))
    assets = [a for a in _live(await snap.rows(ASSETS))
              if str(a.get("connection_id")) == cid]
    if not assets:
        return []
    types_by_id = _index(await snap.rows(ASSET_TYPES), "asset_type_id")
    used_types = {str(a.get("asset_type_id")) for a in assets
                  if str(a.get("asset_type_id")) in types_by_id}
    _, types_complete = await snap.rows_by(TYPE_DATAPOINTS, "asset_type_id", used_types)
    own, own_complete = await snap.rows_by(ASSET_DATAPOINTS, "asset_id",
                                           [a.get("asset_id") for a in assets])
    before = strip_platform(existing)
    after = {**before, **strip_platform(row)}
    cases = []
    for asset in assets:
        type_dps = await _type_datapoints(snap, types_by_id.get(str(asset.get("asset_type_id"))))
        own_live = {str(r.get("datapoint_id")): r
                    for r in _live(own.get(str(asset.get("asset_id")), []))}
        items = _asset_list(type_dps, own_live)
        plain = strip_platform(asset)
        cases.append(_list_case(plain, after, items, plain, before, items))
    new, old, truncated = await _judge_lists(cfg, cases)
    return _list_verdict(new, old, truncated, certain=types_complete and own_complete,
                         what="the connection change")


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
    # A connection of another gateway is changed here too: the call runs on
    # a gateway that is online, and the connection's own may not be. The row
    # keeps its gateway, which applies the change when it is online.
    owner = _gateway_key(existing.get("gateway_id"))
    _check_expected(expected_tsp, existing, "get_connection")
    gateway = changes.pop("gateway_id", None)
    if gateway is not None and (owner is None or not _same_gateway(gateway, owner)):
        _reject("protected_column",
                ["gateway_id cannot be changed through the assistant's tools"],
                f"The connection belongs to {await _gateway_said(snap, existing)}. Moving a "
                "connection to another gateway is done on the board.")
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
        clean["name"] = _check_entity_name(cfg, clean["name"], "connection",
                                           keep=existing.get("name"))
        if clean["name"] != (existing.get("name") or "").strip():
            # unique among the connections of the connection's own gateway
            warnings += await _connection_name_check(store, cfg, snap, clean["name"], cid,
                                                     gateway=owner)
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
    row = _restamp_connection(cfg, store, config, cid, actor, candidate,
                              gateway_id=existing.get("gateway_id"))
    allowed = cfg.connection_allowed
    changed = normalized_diff(
        {k: v for k, v in row.items() if k in allowed},
        {k: v for k, v in existing.items() if k in allowed},
    )
    if not changed:
        return _finish(_ok("no_change", "The connection is already configured this "
                           "way - nothing was written.", changed=False),
                       warnings=warnings, ignored=ignored)
    if set(changed) & set(cfg.connection_columns):
        warnings += await _connection_change_check(cfg, snap, existing, row)
    payload = {c: row.get(c) for c in changed}
    payload.update(connection_id=cid, deleted=False, configured_by=actor, tsp=row["tsp"])
    elsewhere = None
    if _is_elsewhere(store, existing):
        # What only the connection's own gateway can tell: whether it
        # reaches the device as the row now says (when the row changes how
        # the device is reached or read) and what collecting gives.
        not_checked = []
        reads = set(changed) & set(cfg.connection_columns)
        if reads or (changed.get("demo_mode") or {}).get("to") is False:
            not_checked.append(_unchecked_reach(existing))
        if reads:
            not_checked.append(_unchecked_version(store, existing))
        not_checked.append(_unchecked_result([existing]))
        elsewhere = _elsewhere(
            store, [existing],
            f"connection {existing.get('name')!r} belongs to {_gateway_label(existing)}",
            f"{_gateway_names([existing])} restarts the connection's session with the "
            "new settings", not_checked, dry_run=dry_run)
    elsewhere = await _named(snap, elsewhere)
    extra = {"applies_elsewhere": elsewhere} if elsewhere else {}
    if dry_run:
        hint = ("Valid - nothing was written. Show the user the change, then re-call "
                "with dry_run=false.")
        return _finish(_ok("dry_run", _elsewhere_hint(hint, elsewhere) if elsewhere else hint,
                           changed=True, changed_fields=changed,
                           would_write=_preview([(CONNECTIONS, payload)])[0]["row"],
                           **extra),
                       warnings=warnings, ignored=ignored)
    summary_text = ", ".join(f"{c} {v['from']!r} -> {v['to']!r}"
                             for c, v in sorted(changed.items()))
    summary, failure = await _apply(
        store, actor, [(CONNECTIONS, payload)],
        f"updated connection {row.get('name')!r}: {summary_text}",
        f"updated connection '{row.get('name')}': {summary_text}", elsewhere=elsewhere)
    if failure:
        return failure
    hint = ("Updated - the gateway restarts the connection's session with the new "
            "settings; its assets flicker offline/online briefly.")
    return _finish(_done(
        "applied", _elsewhere_hint("Saved.", elsewhere) if elsewhere else hint,
        summary, updated=True, connection_id=cid, changed_fields=changed,
        previous=strip_platform(existing), **extra),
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
    # A connection of another gateway is deleted here too (see
    # update_connection); no asset is on it, so nothing is left to check.
    elsewhere = None
    if _is_elsewhere(store, existing):
        elsewhere = _elsewhere(
            store, [existing],
            f"connection {existing.get('name')!r} belongs to {_gateway_label(existing)}",
            f"{_gateway_names([existing])} closes the connection", dry_run=dry_run)
    elsewhere = await _named(snap, elsewhere)
    extra = {"applies_elsewhere": elsewhere} if elsewhere else {}
    if dry_run:
        hint = (f"Would delete connection {existing.get('name')!r}; nothing was "
                "written. Confirm with the user, then re-call with dry_run=false.")
        return _ok("dry_run", _elsewhere_hint(hint, elsewhere) if elsewhere else hint,
                   changed=True, previous=strip_platform(existing), **extra)
    summary, failure = await _apply(
        store, actor, [(CONNECTIONS, tombstone)],
        f"deleted connection {existing.get('name')!r}",
        f"deleted connection '{existing.get('name')}'", elsewhere=elsewhere)
    if failure:
        return failure
    hint = ("Deleted: the gateway closes the connection. To undo, call "
            "create_connection with the values in 'previous' and the same "
            "connection_id.")
    if elsewhere:
        # create_connection makes a connection on the gateway it runs on, so
        # this gateway cannot bring the other one's connection back.
        hint = _elsewhere_hint("Deleted.", elsewhere) + (
            " To undo, save it again on the board, or call create_connection with the "
            "values in 'previous' and the same connection_id through "
            f"{await _gateway_said(snap, existing)}: a connection is created on the "
            "gateway the call runs on.")
    return _done("deleted", hint, summary, connection_id=cid,
                 previous=strip_platform(existing), **extra)


# ==========================================================================
# Asset types
# ==========================================================================

def _type_document(type_row, dp_rows):
    """A type and its live datapoint rows as a document (see README)."""
    document = {"id": type_row.get("asset_type_id"), "name": type_row.get("name")}
    if not mr.empty(type_row.get("description")):
        document["description"] = type_row.get("description")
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


def _origin_of(row):
    """(preset, preset_version) of a type row, as a copy records them."""
    return tuple(None if mr.empty(row.get(c)) else str(row.get(c)).strip()
                 for c in PRESET_COLUMNS)


def _installed_presets(types):
    """{preset name: newest version} of the presets whose own (shipped)
    types are live in the project."""
    installed = {}
    for row in _live(types):
        if not mr.is_preset_row(row):
            continue
        name = str(row.get("preset")).strip()
        version = str(row.get("preset_version") or "").strip()
        if name not in installed or mr.compare_versions(version, installed[name]) > 0:
            installed[name] = version
    return installed


def _preset_fields(row, installed):
    """What a type row says about presets, for the assistant: nothing for a
    type of a user's own; ``preset_type: true`` for a preset's own,
    read-only type; for a copy of a preset (``preset_type: false``) the
    preset's newest version in this project (``preset_installed_version``,
    null when none of its types is installed) and ``preset_outdated`` when
    that version is newer than the one the copy was made from."""
    if row is None or mr.empty(row.get("preset")):
        return {}
    if mr.is_preset_row(row):
        return {"preset_type": True}
    current = installed.get(str(row.get("preset")).strip())
    return {
        "preset_type": False,
        "preset_installed_version": current,
        "preset_outdated": current is not None and mr.compare_versions(
            current, row.get("preset_version")) > 0,
    }


def _copy_hint(row, fields):
    """The hint for a copy of a preset."""
    made = (f"This type is a copy of the preset {row.get('preset')!r} version "
            f"{row.get('preset_version')!r}; it is a type of its own and changes like "
            "any other.")
    if fields.get("preset_outdated"):
        made += (f" Version {fields['preset_installed_version']!r} of the preset is "
                 "installed now; the copy and its assets stay as they are. Tell the user, "
                 "and only if they want it, compare the copy with the preset's type "
                 "(preset_types) and take changes over with put_type.")
    return made


@_guarded
async def list_types(store, cfg, include_deleted=False):
    include_deleted = _bool_param(include_deleted, "include_deleted")
    snap = _Snapshot(store)
    types = await snap.rows(ASSET_TYPES)
    dps = _live(await snap.rows(TYPE_DATAPOINTS))
    assets = _live(await snap.rows(ASSETS))
    installed = _installed_presets(types)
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
        entry["datapoint_count"] = count.get(tid, 0)
        entry["asset_count"] = used.get(tid, 0)
        entry.update(_preset_fields(row, installed))
        entries.append(entry)
    entries.sort(key=lambda e: (bool(e.get("deleted")), e.get("name") or ""))
    hint = ("Read a type as YAML with get_type; write one with put_type. A preset's "
            "own types (preset_type true) are read-only - copy one (copy_type) to "
            "change it; a copy (preset_type false) records the preset it was made "
            "from, and preset_outdated says a newer version is installed."
            if entries else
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
    used_by = sorted(
        ({"asset_id": a.get("asset_id"), "name": a.get("name")}
         for a in _live(await snap.rows(ASSETS)) if str(a.get("asset_type_id")) == tid),
        key=lambda a: a["name"] or "")
    hint = ("Change the type by editing this YAML and passing it whole to put_type "
            f"with expected_tsp={row.get('tsp')!r}: datapoints left out are "
            "deleted, a datapoint keeps its id when you rename it.")
    fields = _preset_fields(row, _installed_presets(types))
    if mr.is_preset_row(row):
        hint = "This is a preset type and cannot be changed. " + COPY_HINT
    elif fields:
        hint = _copy_hint(row, fields) + " " + hint
        # The preset's own types now installed, to compare the copy with.
        fields["preset_types"] = sorted(
            ({"asset_type_id": t.get("asset_type_id"), "name": t.get("name"),
              "preset_version": t.get("preset_version")}
             for t in _live(types) if mr.is_preset_row(t)
             and str(t.get("preset")).strip() == str(row.get("preset")).strip()),
            key=lambda t: str(t["name"] or ""))
    return _ok("ok", hint, found=True, asset_type=strip_platform(row),
               yaml=mr.dump_document(document),
               datapoint_count=len(document["datapoints"]),
               used_by=used_by, **fields, _meta=_meta(row))


async def _plan_type(store, cfg, snap, document, asset_type_id, actor, preset=None,
                     origin=None):
    """The rows a type document writes. ``preset`` = (name, version) writes
    a preset's own type (write_preset_type); ``origin`` = (name, version)
    records on a new type the preset it is copied from (copy_type)."""
    parsed, problem = mr.parse_document(document)
    if problem:
        _reject("invalid_value", [problem], "Pass the type as a YAML document.")
    if not isinstance(parsed, dict):
        _reject("invalid_value", ["the document must be a mapping with name and datapoints"],
                "See get_type for the format.")
    parsed = {str(k): v for k, v in parsed.items()}
    problems = document_key_problems(parsed, "type")
    if problems:
        _reject("invalid_value", problems,
                f"Top-level keys: {', '.join(_DOCUMENT_KEYS)}.")
    if parsed.get("id") not in (None, "") and parsed.get("asset_type_id") not in (None, "") \
            and str(parsed["id"]) != str(parsed["asset_type_id"]):
        _reject("invalid_value", ["id and asset_type_id disagree"], "Give id once.")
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

    doc_origin = (parsed.get("preset"), parsed.get("preset_version"))
    if preset is None:
        if live_existing is not None and mr.is_preset_row(live_existing):
            _reject("preset",
                    [f"type {live_existing.get('name')!r} is part of the preset "
                     f"{live_existing.get('preset')!r} and cannot be changed"],
                    COPY_HINT)
        if not all(mr.empty(v) for v in doc_origin):
            # A copy's document (get_type) names the preset it was made
            # from: written back unchanged, it is kept; it is never set or
            # changed here (copy_type records it).
            if existing is None or not mr.is_preset_copy(existing) or \
                    tuple("" if mr.empty(v) else str(v).strip() for v in doc_origin) != \
                    tuple(str(existing.get(c) or "").strip() for c in PRESET_COLUMNS):
                _reject("preset",
                        ["preset and preset_version say which preset a copy was made "
                         "from; only copy_type writes them, and preset types are shipped "
                         "by the app"],
                        "Leave preset and preset_version out, or as get_type gives them "
                        "for a copy (a copy of a preset type is a type of your own).")
            origin = _origin_of(existing)
    else:
        if existing is not None and not mr.is_preset_row(existing) \
                and (live_existing is not None or mr.is_preset_copy(existing)):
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
                "Split the type into two types.")
    defaults, problems = mr.parse_defaults(parsed.get("defaults"), level="type")
    if problems:
        _reject("invalid_value", problems, "Fix the defaults block.")

    # A preset's rows are read also without a type row: a first load that
    # stopped before its type row (written last) left datapoint rows.
    stored = (await snap.rows(TYPE_DATAPOINTS, asset_type_id=tid)
              if existing is not None or preset is not None else [])
    stored_by_id = _index(stored, "datapoint_id")
    live_stored = {k: r for k, r in stored_by_id.items() if not r.get("deleted")}

    parsed_entries, problems = parse_entries(raw_points, "type", defaults)
    if problems:
        _reject("invalid_value", problems, "Fix every listed datapoint and retry.")
    # Ids: explicit, else the live datapoint of this type with exactly this
    # name, else a new id from the name.
    assigned, generated_ids, problems = assign_datapoint_ids(
        parsed_entries, "type", pools=[live_stored], accepted=set(stored_by_id))
    if problems:
        _reject("invalid_value", problems, "Fix every listed datapoint and retry.")
    desired = {dp_id: mr.full_row(result["columns"], "type") for dp_id, result in assigned}

    # The app's per-datapoint validation (a type has no connection), for
    # the rows this call writes: a row that stays as stored is not judged
    # again, so an old row the app's rules have since tightened on does not
    # block the rest of the type.
    items = []
    for dp_id, row in desired.items():
        current = live_stored.get(dp_id)
        if live_existing is not None and current is not None and \
                not mr.row_diff(row, current, mr.row_columns("type")):
            continue
        context = datapoint_context("type", dp_id, mr.merge_datapoint(None, row),
                                    asset_type_id=tid)
        items.append((dp_id, row, context))
    checked, problems, hook_warnings = await check_rows_async(
        cfg.validate_datapoint, items, "type")
    if problems:
        _reject("validation_error", problems,
                "Fix every listed problem and retry (dry_run first).")
    desired.update(checked)
    warnings += hook_warnings

    # The rows.
    type_row = {"asset_type_id": tid, "name": name, "description": description}
    if preset is not None:
        type_row["preset"], type_row["preset_version"] = preset
    elif origin is not None:
        type_row["preset"], type_row["preset_version"] = origin
    type_row = _stamp(type_row, actor)
    type_changes = None
    if live_existing is None:
        type_changes = {c: {"from": None, "to": type_row.get(c)}
                        for c in TYPE_COLUMNS + PRESET_COLUMNS if type_row.get(c) is not None}
    else:
        type_changes = mr.row_diff(type_row, live_existing,
                                   TYPE_COLUMNS + (PRESET_COLUMNS if preset else ()))
    writes = []
    type_write = None
    if live_existing is None or type_changes:
        type_write = (ASSET_TYPES, _null_stale(dict(type_row), existing))
        writes.append(type_write)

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
    if preset is not None and type_write is not None:
        # A preset's type row, which carries its version, goes last: a load
        # that stops midway leaves the stored version as it was, so the next
        # load of the new version sees it as newer and writes what is missing.
        writes.remove(type_write)
        writes.append(type_write)

    if live_existing is None and len(_live(types)) >= cfg.max_types and preset is None:
        _reject("limit_exceeded", [f"the project already has {len(_live(types))} types "
                                   f"(limit {cfg.max_types})"],
                "Delete unused types first.")
    if existing is not None and existing.get("deleted"):
        warnings.append(f"type {tid} was deleted before - writing it revives the id")
    if removed:
        warnings += await _users_of_removed(snap, tid, removed)
    warnings += await _type_param_warnings(snap, tid, desired)
    reach = {"assets": [], "count": 0, "truncated": False}
    if writes:
        reach, reach_warnings = await _type_reach(
            cfg, snap, tid, live_stored, desired, live_existing,
            judge=any(table == TYPE_DATAPOINTS for table, _ in writes))
        warnings += reach_warnings
    return {
        "id": tid, "created": live_existing is None, "existing": live_existing,
        "writes": writes, "type_changes": type_changes or {},
        "added": sorted(added), "changed": sorted(changed), "removed": removed,
        "unchanged": unchanged, "generated_ids": generated_ids,
        "warnings": warnings, "name": name, "reach": reach,
    }


# The hook's row to a row to write (kept under its 2.2 name).
_datapoint_from_hook = row_from_hook


def _reach_fields(reach):
    """The response fields that say what a type change reaches."""
    fields = {"affected_assets": reach["assets"], "affected_count": reach["count"]}
    if reach["truncated"]:
        fields["affected_truncated"] = True
    return fields


def _case_twins(ids, others):
    """{id: other} for the ids of ``ids`` that differ from an id of
    ``others`` only in case."""
    folded = {}
    for other in others:
        folded.setdefault(str(other).casefold(), str(other))
    twins = {}
    for datapoint_id in ids:
        other = folded.get(str(datapoint_id).casefold())
        if other is not None and other != datapoint_id:
            twins[datapoint_id] = other
    return twins


def _case_collisions(type_ids, own_by_asset):
    """Problems and warnings for type datapoint ids that differ only in case
    from an own row of an asset of the type: the gateway would collect both.
    Refused for an id in upper or mixed case (only accepted since 3.1, so
    nothing 3.0 accepted is refused); a warning for a lower-case one."""
    problems, warnings = [], []
    for asset, own_ids in own_by_asset:
        for datapoint_id, other in sorted(_case_twins(type_ids, own_ids).items()):
            text = (f"datapoint id {datapoint_id!r} of the type differs only in case from "
                    f"the own datapoint {other!r} of asset {_asset_label(asset)}: "
                    "the asset would collect both")
            if mr.is_new_datapoint_id(datapoint_id):
                warnings.append(text + f" - give the type the id {other!r} instead")
            else:
                problems.append(text)
    return problems, warnings


async def _type_users(snap, tid):
    """[(asset, connection or None)] of the live assets of the type; the
    connection only when it is live (nothing collects the asset otherwise)."""
    connections = None
    users = []
    for asset in _live(await snap.rows(ASSETS)):
        if str(asset.get("asset_type_id")) != tid:
            continue
        connection = None
        if not mr.empty(asset.get("connection_id")):
            if connections is None:
                connections = _index(await snap.rows(CONNECTIONS), "connection_id")
            connection = connections.get(str(asset.get("connection_id")))
            if connection is not None and connection.get("deleted"):
                connection = None
        users.append((asset, connection))
    return users


async def _type_reach(cfg, snap, tid, live_stored, desired, live_existing, judge=True):
    """What a type change reaches: every live asset of the type, with the
    datapoints the change adds, changes and removes on it as the gateway
    will collect them (its own rows over the type's), and which of them the
    app's hook says it would break.

    The datapoints whose row changes are judged on every asset that has a
    live connection, with its own rows over them, its address parameters
    and its connection's driver (see _judge_lists for what is refused); a
    refusal carries the reach too. Reads: asset_instances and connections
    once, the assets' own rows (one read per asset up to PER_ENTITY_READS,
    else one read of the whole table). Returns (reach, warnings)."""
    users = await _type_users(snap, tid)
    reach = {"assets": [], "count": len(users), "truncated": False}
    if not users:
        return reach, []
    after = {dp_id: mr.merge_datapoint(None, row) for dp_id, row in desired.items()}
    # A type that was not live has no list its assets collect now.
    before = ({dp_id: mr.merge_datapoint(None, row) for dp_id, row in live_stored.items()}
              if live_existing is not None else {})
    changed = {dp_id for dp_id, row in after.items()
               if dp_id not in before or mr.row_diff(row, before[dp_id], mr.DATAPOINT_COLUMNS)}
    removed = sorted(set(before) - set(after))
    own, own_complete = await snap.rows_by(ASSET_DATAPOINTS, "asset_id",
                                           [a.get("asset_id") for a, _ in users])
    own_live = {str(a.get("asset_id")): {str(r.get("datapoint_id")): r
                                          for r in _live(own.get(str(a.get("asset_id")), []))}
                for a, _ in users}

    # Ids new to the type that differ only in case from an asset's own row.
    new_ids = [dp_id for dp_id in after if dp_id not in before]
    problems, warnings = _case_collisions(
        new_ids, [(a, own_live[str(a.get("asset_id"))]) for a, _ in users])
    if problems:
        _reject("invalid_value", problems,
                "Give the type datapoint the asset's id exactly as stored, so the "
                "asset's own row lies over it, or choose another id.",
                **_reach_fields(reach))

    failures_new, failures_old, truncated = [], [], False
    if judge and changed and cfg.validate_datapoint is not None:
        cases = []
        for asset, connection in users:
            if connection is None:
                continue
            mine = own_live[str(asset.get("asset_id"))]
            plain, plain_connection = strip_platform(asset), strip_platform(connection)
            items_after = _asset_list(after, mine)
            cases.append(_list_case(
                plain, plain_connection, {k: v for k, v in items_after.items() if k in changed},
                plain, plain_connection, _asset_list(before, mine)))
        failures_new, failures_old, truncated = await _judge_lists(cfg, cases)

    breaks, fails_already = {}, {}
    for asset, datapoint_id, _ in failures_new:
        breaks.setdefault(str(asset.get("asset_id")), []).append(datapoint_id)
    for asset, datapoint_id, _ in failures_old:
        fails_already.setdefault(str(asset.get("asset_id")), []).append(datapoint_id)

    entries = []
    for asset, connection in users:
        aid = str(asset.get("asset_id"))
        mine = own_live[aid]
        seen = {"added": [], "changed": [], "removed": []}
        hidden, kept = [], []
        for dp_id in sorted(changed):
            if dp_id not in before:
                seen["added"].append(dp_id)
            elif mr.row_diff(mr.merge_datapoint(after[dp_id], mine.get(dp_id)),
                             mr.merge_datapoint(before[dp_id], mine.get(dp_id)),
                             mr.DATAPOINT_COLUMNS):
                seen["changed"].append(dp_id)
            else:
                hidden.append(dp_id)
        for dp_id in removed:
            (kept if dp_id in mine else seen["removed"]).append(dp_id)
        params, _ = mr.parse_address_params(asset.get("address_params"))
        params = params or {}
        issues_after = mr.address_param_issues(_merged_list(after, mine), params)
        issues_before = mr.address_param_issues(_merged_list(before, mine), params)
        missing = sorted({name for dp_id, found in issues_after.items()
                          for kind, name in found - issues_before.get(dp_id, set())
                          if kind == "missing"})
        entries.append({
            "asset_id": asset.get("asset_id"),
            "name": asset.get("name"),
            "connection_id": asset.get("connection_id"),
            "gateway_id": connection.get("gateway_id") if connection is not None else None,
            "collected": connection is not None,
            "datapoints": seen,
            "unchanged_by_own_rows": hidden,
            "kept_by_own_rows": kept,
            "missing_params": missing,
            "breaks": sorted(breaks.get(aid, [])),
            "fails_already": sorted(fails_already.get(aid, [])),
        })
    entries.sort(key=lambda e: (not e["breaks"], str(e["name"] or "")))
    reach["assets"] = entries[:FAILING_ASSETS_CAP]
    reach["truncated"] = len(entries) > FAILING_ASSETS_CAP
    for entry in entries:
        if entry["kept_by_own_rows"]:
            warnings.append(
                f"asset {entry['name']!r} keeps {', '.join(entry['kept_by_own_rows'][:10])} "
                "through its own row(s) after the type drops it: the row alone must "
                "then say how to read it (remove the row to drop the datapoint there too)")
    warnings += _list_verdict(failures_new, failures_old, truncated, certain=own_complete,
                              what="the type change", **_reach_fields(reach))
    return reach, warnings


async def _users_of_removed(snap, tid, removed):
    users = [a for a in _live(await snap.rows(ASSETS)) if str(a.get("asset_type_id")) == tid]
    if not users:
        return []
    return [f"{len(removed)} datapoint(s) leave the type ({', '.join(removed[:10])}); "
            f"the {len(users)} asset(s) of the type stop collecting them, readings stay"]


async def _type_param_warnings(snap, tid, desired, cap=25):
    """Address parameters the type's addresses need that its assets do not
    set. Approximate: an asset's own row may replace the address."""
    needed = {}
    for dp_id, row in desired.items():
        names, _ = mr.datapoint_placeholders(dp_id, row)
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
                    actor, preset=None, origin=None, snap=None, before_write=None):
    snap = snap or _Snapshot(store)
    plan = await _plan_type(store, cfg, snap, document, asset_type_id, actor, preset,
                            origin)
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
    if plan["writes"]:
        report.update(_reach_fields(plan["reach"]))
    if not plan["writes"]:
        return _finish(_ok("no_change", "The type already says exactly this - nothing "
                           "was written.", changed=False, **report),
                       warnings=plan["warnings"])
    if dry_run:
        return _finish(_ok("dry_run", "Valid - nothing was written. Show the user the "
                           "changes, then re-call with dry_run=false.",
                           changed=True, would_write=_preview(plan["writes"]), **report),
                       warnings=plan["warnings"])
    if before_write is not None:
        # The preset loader's last look before it writes (another loader
        # may have written a newer version meanwhile).
        stop = await before_write(plan)
        if stop is not None:
            return stop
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
async def copy_type(store, cfg, asset_type_id=None, name=None, description=None,
                    dry_run=False, configured_by=None):
    """A new type with the datapoints of another one (D16: a type like
    another is a copy, not derived from it). The source is read and its
    document written as a new type, through the same checks as put_type:
    everything is validated before anything is written. The copy has its own
    id and its own datapoint rows under the same datapoint ids; changing
    either type later leaves the other as it is. The copy of a preset's type
    (or of a copy of one) records the preset's name and version in
    ``preset`` and ``preset_version`` (D16); written by a user, it is not a
    preset type and can be changed. The response names the source under
    ``copied_from``."""
    dry_run = _bool_param(dry_run, "dry_run")
    actor = _actor(configured_by)
    snap = _Snapshot(store)
    source = _find(await snap.rows(ASSET_TYPES), "asset_type_id", asset_type_id,
                   "asset type", "list_types")
    sid = str(source.get("asset_type_id"))
    if source.get("deleted"):
        _reject("not_found", [f"type {source.get('name')!r} was deleted"],
                "Copy a live type (list_types), or revive this one with put_type and "
                "its previous document.")
    if not isinstance(name, str) or not name.strip():
        _reject("invalid_name", ["the copy needs a name of its own"],
                "Pass name: type names are unique among the project's types.")
    if description is not None and not isinstance(description, str):
        description = str(description)
    document = _type_document(source, await snap.rows(TYPE_DATAPOINTS, asset_type_id=sid))
    for key in ("id",) + PRESET_COLUMNS:
        document.pop(key, None)
    origin = _origin_of(source) if not mr.empty(source.get("preset")) else None
    document["name"] = name.strip()
    if description is not None:
        if description.strip():
            document["description"] = description
        else:
            document.pop("description", None)
    response = await _put_type(store, cfg, document, None, None, dry_run, actor,
                               origin=origin)
    if response.get("ok"):
        response["copied_from"] = {c: source.get(c) for c in
                                   ("asset_type_id", "name", "preset", "preset_version")}
        if response.get("status") == "applied" and response.get("verified"):
            response["hint"] = ("Copied. The copy is a type of its own: change it with "
                                "get_type and put_type, and give machines the copy with "
                                "update_asset asset_type_id.")
            if origin is not None:
                response["hint"] += (f" It records that it was made from the preset "
                                     f"{origin[0]!r} version {origin[1]!r}; a newer "
                                     "version of the preset never changes it.")
    return response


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
    if mr.is_preset_row(existing):
        _reject("preset", [f"type {existing.get('name')!r} is part of the preset "
                           f"{existing.get('preset')!r} and cannot be deleted"],
                "Preset types stay; simply do not use it.")
    _check_expected(expected_tsp, existing, "get_type")
    users = [a for a in _live(await snap.rows(ASSETS)) if str(a.get("asset_type_id")) == tid]
    if users:
        _reject("in_use",
                [f"{len(users)} asset(s) use the type: "
                 + ", ".join(sorted(a.get("name") or a.get("asset_id") for a in users))],
                "Give those assets another type (update_asset asset_type_id) or delete "
                "them first.")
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
# Types as files (3.3, decision D13)
# ==========================================================================

# The label an imported preset's rows carry (configured_by). Anything but
# agent and board makes a row a preset's own (model_rows.is_preset_row), so
# the tools treat it like a bundled preset, and it tells the two apart in the
# tables without a column of its own.
IMPORTED_PRESET_LABEL = "preset_file"

_PLAN_FIELDS = ("asset_type_id", "created", "changed", "type_changes", "datapoints",
                "generated_ids", "affected_assets", "affected_count", "affected_truncated",
                "stored_preset_version", "outdated_copies", "failing_assets", "warnings")


def _file_of(row, dp_rows):
    """The type file of a stored type: the document of get_type under
    ``type``; a preset's own type also names its preset and version at the
    top, a copy keeps where it came from inside the document."""
    document = _type_document(row, dp_rows)
    out = {}
    if mr.is_preset_row(row):
        out["preset"] = str(row.get("preset")).strip()
        out["preset_version"] = str(row.get("preset_version") or "").strip()
        for key in tf.PRESET_KEYS:
            document.pop(key, None)
    out["type"] = document
    return out


@_guarded
async def export_type(store, cfg, asset_type_id=None):
    """The type file of one type: YAML text with the type's id and its
    datapoint ids, for the assistant to hand to the user. Importing it
    again, here or in another installation, updates the same type."""
    snap = _Snapshot(store)
    types = await snap.rows(ASSET_TYPES)
    row = _find(types, "asset_type_id", asset_type_id, "asset type", "list_types")
    if row.get("deleted"):
        _reject("not_found", [f"type {row.get('name')!r} was deleted"],
                "Export a live type (list_types).")
    tid = str(row.get("asset_type_id"))
    dps = await snap.rows(TYPE_DATAPOINTS, asset_type_id=tid)
    text = mr.dump_document(_file_of(row, dps))
    size = len(text.encode("utf-8"))
    if size > tf.MAX_FILE_BYTES:
        _reject("limit_exceeded",
                [f"the file would be {size // 1024} KiB (limit {tf.MAX_FILE_BYTES // 1024} "
                 "KiB); an import would refuse it"],
                "Split the type into two types first.")
    extra = {}
    if mr.is_preset_row(row):
        kind = "preset"
        hint = ("This is a preset's own type: the file names the preset and its version, so "
                "importing it elsewhere installs a read-only preset (an app that ships the "
                "same preset refuses it). To adapt it, copy it (copy_type) and export the copy.")
    elif not mr.empty(row.get("preset")):
        kind = "copy"
        extra = {"preset": row.get("preset"), "preset_version": row.get("preset_version")}
        hint = (f"This type is a copy of the preset {row.get('preset')!r} version "
                f"{row.get('preset_version')!r}; the file records that inside the type and "
                "stays a plain type file. A machine builder who wants to ship it as a "
                "preset of their own adds preset and preset_version at the top of the file.")
    else:
        kind = "type"
        hint = ("Give the file to the user as text to save (for example as file_name); "
                "importing it again, here or in another installation, updates this same type.")
    return _ok("ok", hint, found=True, asset_type_id=tid, name=row.get("name"), kind=kind,
               file=text, file_name=tf.file_name_for(row.get("name")), bytes=size,
               datapoint_count=len(_live(dps)), **extra)


@_guarded
async def export_type_file(store, cfg, asset_type_id=None):
    """``export_type``, stored as a file in the app's export namespace
    (3.4): the response has ``url`` (a link the user opens), ``namespace``,
    ``key``, ``file_name`` and ``bytes`` instead of ``file``. Each call
    stores a new file under a key of its own; nothing in a table changes.
    Where the deployment gives no link (``url`` null) the text is returned
    as ``file`` as well."""
    response = await export_type(store, cfg, asset_type_id)
    if not response.get("ok"):
        return response
    text = response.pop("file")
    try:
        stored = await sf.store_type_file(store.ironflock, cfg.export_namespace,
                                          response["file_name"], text)
    except sf.FileProblem as p:
        out = _file_problem(p)
        out.pop("result", None)
        return out
    response.update(stored, stored=True)
    if stored["url"]:
        response["hint"] = (
            f"Give the user the link (url) to download {stored['file_name']}; it opens for "
            "people signed in to IronFlock who may read this app's data. The stored file is "
            "a copy and is deleted after a while: export again for a new link. "
            + response["hint"].replace("Give the file to the user as text to save (for "
                                       "example as file_name); importing", "Importing"))
    else:
        response["file"] = text
        response["hint"] = ("This installation gives no download link: give the user the "
                            "file as text to save as file_name. " + response["hint"])
    return response


def _plan_fields(response):
    return {k: response[k] for k in _PLAN_FIELDS if k in response}


def _token(parsed, response):
    """A short fingerprint of exactly this file and exactly the change the
    dry run showed: the real call must name it, so an overwrite happens only
    after the dry run was made and the change has not moved since."""
    body = {
        "file": parsed["content_sha256"], "preset": parsed["preset"],
        "version": parsed["preset_version"], "origin": parsed["origin"],
        "type_changes": response.get("type_changes"),
        "datapoints": response.get("datapoints"),
        "affected": sorted(str(a.get("asset_id")) for a in
                           response.get("affected_assets") or []),
        "affected_count": response.get("affected_count"),
    }
    text = json.dumps(body, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _refuse(code, problems, hint, **extra):
    _reject(code, problems, hint, result="refused", **extra)


def _confirmation_needed(parsed, response, kind):
    """Refuse the real call of an overwrite whose dry run was not shown."""
    token = _token(parsed, response)
    return token, _rejected(
        "confirmation_required",
        [f"this import changes the stored type {response.get('asset_type_id')!r}; the user "
         "has to see what changes and which machines it reaches first"],
        "Call import_type with dry_run=true, show the user type_changes, datapoints and "
        "affected_assets, and after they agree call again with dry_run=false and "
        "confirm set to the dry run's confirm.",
        result="refused", kind=kind, confirm=token, needs_confirmation=True,
        **_plan_fields(response))


async def _stored_type(snap, tid):
    types = await snap.rows(ASSET_TYPES)
    by_id = _index(types, "asset_type_id")
    return types, by_id.get(tid) or by_id.get(tid.lower())


def _file_problem(p):
    """The response of a ``stored_files.FileProblem``."""
    if p.failed:
        return _failed(p.code, "; ".join(p.problems), p.hint, result="refused",
                       problems=p.problems, **p.extra)
    return _rejected(p.code, p.problems, p.hint, result="refused", **p.extra)


async def _file_source(store, cfg, file, namespace, key):
    """(text, source) of an import: the ``file`` text, or the stored file
    ``namespace``/``key`` (3.4). Exactly one of the two."""
    stored = not (mr.empty(namespace) and mr.empty(key))
    given = file is not None and not (isinstance(file, str) and not file.strip())
    if stored and given:
        _refuse("invalid_value",
                ["give the type file one way: as file (the text) or as namespace and key "
                 "(a stored file), not both"],
                "An attached file is passed as namespace and key; pasted text as file.")
    if not stored:
        if not given:
            _refuse("invalid_value",
                    ["no type file: pass file (the YAML text), or namespace and key of a "
                     "file attached in the chat"],
                    "Ask the user to attach the type file in the chat or to paste its text.")
        return file, None
    if mr.empty(namespace) or mr.empty(key):
        _refuse("invalid_value", ["namespace and key belong together: give both, as the chat "
                                  "named the attached file"],
                "Pass namespace and key exactly as the chat gave them.")
    try:
        return await sf.read_type_file(store.ironflock, cfg.import_namespaces, namespace, key)
    except sf.FileProblem as p:
        raise _Reject(_file_problem(p)) from None


@_guarded
async def import_type(store, cfg, file=None, dry_run=False, confirm=None,
                      configured_by=None, namespace=None, key=None):
    """Import a type file (``export_type``, or a machine builder's preset
    file), given as text (``file``) or, since 3.4, as a stored file
    (``namespace`` and ``key``: a file attached in the app's chat tile, read
    from a namespace the app allows; ``stored_files``). After the text is
    read both take the same path; a stored file's response has ``source``.

    * **A plain file** (no preset name) is written under its ids like
      ``put_type``. A new type is written at once; a stored type of the
      same id is overwritten only by a call that names the ``confirm`` of a
      dry run (the changes and the machines it reaches are in that dry
      run).
    * **A preset file** (``preset`` and ``preset_version``) goes through
      ``write_preset_type``: it becomes a read-only preset type, replaced
      only by a newer version (the same or an older one changes nothing),
      copies are never touched and the response names the outdated ones.

    ``result``: ``written``, ``would_write`` (dry run), ``unchanged``,
    ``ignored`` (an older or the same version of a preset) or ``refused``.
    The file's id, a bundled preset's name or id, a type of the user's
    under a preset's id and a taken type name are refused."""
    dry_run = _bool_param(dry_run, "dry_run")
    actor = _actor(configured_by)
    if confirm is not None and not isinstance(confirm, str):
        _reject("invalid_value", ["confirm must be the text a dry run returned"],
                "Pass the confirm of the dry run, or leave it out.")
    file, source = await _file_source(store, cfg, file, namespace, key)
    try:
        response = await _import_text(store, cfg, file, dry_run, confirm, actor)
    except _Reject as r:
        response = r.response
    if source is not None:
        response["source"] = source
    return response


async def _import_text(store, cfg, file, dry_run, confirm, actor):
    if isinstance(file, str) and len(file.encode("utf-8")) > tf.MAX_FILE_BYTES:
        _refuse("limit_exceeded",
                [f"the file is larger than {tf.MAX_FILE_BYTES // 1024} KiB"],
                "A type file holds one type; check that this is the file.")
    parsed, problems = tf.parse_type_file(file)
    if problems:
        _refuse("invalid_value", problems,
                "A type file is what export_type gives (or a preset file of the same "
                "format); fix what is listed. Nothing was written.")
    names, ids = cfg.bundled()
    tid = parsed["asset_type_id"]
    if parsed["preset"] is not None:
        response = await _import_preset(store, cfg, parsed, dry_run, confirm, names, ids)
    else:
        response = await _import_plain(store, cfg, parsed, dry_run, confirm, actor, ids)
    if parsed["warnings"]:
        response["warnings"] = response.get("warnings", []) + parsed["warnings"]
    return response


async def _import_plain(store, cfg, parsed, dry_run, confirm, actor, bundled_ids):
    tid = parsed["asset_type_id"]
    if tid.lower() in bundled_ids:
        _refuse("bundled_preset",
                [f"{tid!r} is the id of a preset type this app ships; the app writes it "
                 "back at every start"],
                "A plain file cannot use a preset's id. Copy the preset (copy_type) and "
                "export the copy, which has an id of its own.")
    async with cfg.lock:
        snap = _Snapshot(store)
        _, stored = await _stored_type(snap, tid)
        live = stored if stored is not None and not stored.get("deleted") else None
        if live is not None and mr.is_preset_row(live):
            _refuse("preset",
                    [f"{tid!r} is a preset's own type ({live.get('preset')!r} "
                     f"{live.get('preset_version')!r}) and is read-only"],
                    "A plain file never replaces a preset's type. Copy the preset "
                    "(copy_type) and import the file under the copy's id, or give the "
                    "file an id of its own (leave id out of a copy).")
        warnings = []
        origin = parsed["origin"]
        if live is not None:
            kept = _origin_of(live) if not mr.empty(live.get("preset")) else None
            if origin != kept:
                if origin is not None:
                    warnings.append("the file says the type was copied from the preset "
                                    f"{origin[0]!r} {origin[1]!r}; the stored type's own "
                                    "record is kept")
            origin = kept
        try:
            plan = await _put_type(store, cfg, dict(parsed["document"]), None, None, True,
                                   actor, origin=origin, snap=snap)
        except _Reject as r:
            if r.response.get("code") == "already_exists":
                other = (r.response.get("asset_type") or {}).get("asset_type_id")
                r.response.update(
                    result="refused", hint=(
                        f"The name {parsed['name']!r} belongs to another type"
                        + (f" ({other})" if other else "")
                        + " in this installation, and an import never merges by name. "
                        "Rename one of the two, or import the file again after that "
                        "(the file's id stays)."))
            else:
                r.response.setdefault("result", "refused")
            raise
        kind = "type"
        if plan["status"] == "no_change":
            plan.update(result="unchanged", kind=kind)
            return _finish(plan, (plan.get("warnings") or []) + warnings)
        overwrite = not plan["created"]
        token = _token(parsed, plan)
        if dry_run:
            hint = ("Valid - nothing was written. Show the user what changes "
                    + ("and which machines it reaches (affected_assets), then call "
                       "import_type again with dry_run=false and confirm set to this "
                       "confirm." if overwrite else
                       "(a new type), then call again with dry_run=false."))
            fields = {k: v for k, v in plan.items() if k != "would_write"}
            fields.update(status="dry_run", hint=hint, result="would_write", kind=kind,
                          needs_confirmation=overwrite)
            if overwrite:
                fields["confirm"] = token
            return _finish(fields, (plan.get("warnings") or []) + warnings)
        if overwrite and confirm != token:
            return _confirmation_needed(parsed, plan, kind)[1]
        done = await _put_type(store, cfg, dict(parsed["document"]), None, None, False,
                               actor, origin=origin)
        done.update(result="written" if done.get("ok") and done.get("status") == "applied"
                    else ("unchanged" if done.get("ok") else "refused"), kind=kind)
        return _finish(done, (done.get("warnings") or []) + warnings)


def _classify_preset(response, version):
    """(result, response): what a write_preset_type answer means for an
    import. The loader rewrites the stored rows of the same version (it
    completes a load that stopped midway); an import never does: a file
    whose version is not newer changes nothing."""
    if not response.get("ok"):
        return ("refused" if response.get("status") == "rejected" else "failed"), response
    if response.get("older_version"):
        return "ignored", response
    if response.get("status") == "no_change":
        return "unchanged", response
    stored = response.get("stored_preset_version")
    if stored is not None and mr.compare_versions(version, stored) == 0:
        response = {k: v for k, v in response.items()
                    if k not in ("would_write", "affected_assets", "affected_count")}
        response.update(
            status="no_change", changed=False, same_version_differs=True,
            hint=(f"The project has version {stored!r} of this preset; the file is the same "
                  "version with other content, and an import changes nothing then. The "
                  "builder raises preset_version to ship the change. Nothing was written."))
        return "ignored", response
    return None, response


async def _import_preset(store, cfg, parsed, dry_run, confirm, bundled_names, bundled_ids):
    tid, name, version = parsed["asset_type_id"], parsed["preset"], parsed["preset_version"]
    if name.lower() in bundled_names or tid.lower() in bundled_ids:
        _refuse("bundled_preset",
                [f"the preset {name!r} / type {tid!r} is one this app ships; it writes it "
                 "back at every gateway start, so an imported file could not stay"],
                "The app's own presets change only with an app release. Import the file "
                "under another preset name and type id, or use the bundled preset.")
    snap = _Snapshot(store)
    types, stored = await _stored_type(snap, tid)
    live = stored if stored is not None and not stored.get("deleted") else None
    if live is not None and not mr.is_preset_row(live):
        own = ("a copy of the preset " + repr(live.get("preset"))
               if mr.is_preset_copy(live) else "a type of your own")
        _refuse("preset",
                [f"{tid!r} is {own} ({live.get('name')!r}); a preset file never replaces "
                 "a user's type"],
                "Give the preset type an id of its own (the machine builder's file), or "
                "delete or rename the type of that id if it is not needed; the "
                "preset would then be installed.")
    if live is not None and str(live.get("preset")).strip() != name:
        _refuse("preset",
                [f"{tid!r} belongs to the preset {live.get('preset')!r}, the file says "
                 f"{name!r}"],
                "A preset's type id belongs to one preset; ask the builder for a file with "
                "ids of its own.")
    own_id = str(live.get("asset_type_id")) if live is not None else tid
    clash = [t for t in _live(types) if (t.get("name") or "").strip() == parsed["name"]
             and str(t.get("asset_type_id")) != own_id]
    if clash:
        _refuse("already_exists",
                [f"a type named {parsed['name']!r} already exists "
                 f"({clash[0].get('asset_type_id')})"],
                "Type names are unique and an import never merges by name: rename that "
                "type, or have the builder rename the preset's type.",
                asset_type=strip_platform(clash[0]))
    kind = "preset"

    async def load(dry):
        return await write_preset_type(store, cfg, dict(parsed["document"]), name, version,
                                       dry_run=dry, configured_by=IMPORTED_PRESET_LABEL)

    plan = await load(True)
    result, plan = _classify_preset(plan, version)
    if result is not None:
        plan.update(result=result, kind=kind)
        return plan
    overwrite = not plan.get("created")
    token = _token(parsed, plan)
    if dry_run:
        plan = {k: v for k, v in plan.items() if k != "would_write"}
        plan.update(
            result="would_write", kind=kind, needs_confirmation=overwrite,
            hint=("Valid - nothing was written. "
                  + ("Show the user what changes, the machines on the preset's type that "
                     "follow it (affected_assets) and the copies that become outdated "
                     "(outdated_copies), then call import_type again with dry_run=false and "
                     "confirm set to this confirm." if overwrite else
                     "The preset is new here; call again with dry_run=false to install "
                     "it.")))
        if overwrite:
            plan["confirm"] = token
        return plan
    if overwrite and confirm != token:
        return _confirmation_needed(parsed, plan, kind)[1]
    done = await load(False)
    result, done = _classify_preset(done, version)
    if result is None:
        result = "written" if done.get("status") == "applied" else "unchanged"
    done.update(result=result, kind=kind)
    return done


# ==========================================================================
# Assets
# ==========================================================================

def _no_tree(fields):
    """Assets do not contain other assets: a caller that still sends the
    column of the dropped asset tree is told so instead of being ignored."""
    if "parent_asset_id" in fields:
        _reject("invalid_value",
                ["parent_asset_id: assets do not contain other assets - an asset is "
                 "one machine or device on one connection"],
                "Leave parent_asset_id out. Plant and machine structure is not kept "
                "by this app.")


async def _resolve_refs(store, cfg, snap, candidate, asset_id, pending_connection=None,
                        check=("connection_id", "asset_type_id")):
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
                # By name: this gateway's connection first, else the one
                # connection of the project with that name.
                named = [c for c in _live(connections)
                         if (c.get("name") or "").strip() == str(cid).strip()]
                named = [c for c in named if _on_this_gateway(store, c)] or named
                if len(named) > 1:
                    _ambiguous("connection", "connection_id", str(cid).strip(), named)
                found = named[0] if named else None
            if found is None or found.get("deleted"):
                _reject("not_found",
                        [f"connection {cid!r} "
                         + ("was deleted" if found is not None else "does not exist")],
                        "Name a live connection (list_connections with all_gateways "
                        "true shows every gateway's), or create one first.")
            # A connection of another gateway is a connection like any other
            # here: an asset belongs to the project and reaches its gateway
            # through its connection (the caller says what that means for
            # the change, see _elsewhere).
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
    return connection, type_row, warnings


def _coerce_asset(clean, cfg=None):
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
        if cfg is not None and cfg.address_params_as_text and params is not None:
            params = mr.format_address_params(params)
        clean["address_params"] = params
    if "description" in clean and clean["description"] is not None \
            and not isinstance(clean["description"], str):
        clean["description"] = str(clean["description"])
    for column in ("asset_type_id", "connection_id"):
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
    """{datapoint_id: row} of what an asset of the type collects from it (see
    _type_datapoints). One read of asset_type_datapoints."""
    return await _type_datapoints(snap, type_row)


def _parse_datapoint_list(datapoints, defaults):
    """(entries, defaults) from a list, a YAML/JSON text of a list or of a
    {defaults, datapoints} mapping, plus a separate defaults object."""
    if datapoints is None:
        return [], {}
    _, _, entries, block, problems, _ = read_document(datapoints, "asset", defaults)
    if problems:
        code = "limit_exceeded" if any("(limit" in p for p in problems) else "invalid_value"
        _reject(code, [p if p.startswith(("datapoints", "defaults")) else f"datapoints: {p}"
                       for p in problems],
                "Pass datapoints as a list of entries, or a mapping with defaults and "
                "datapoints.")
    block, problems = mr.parse_defaults(block, level="asset")
    if problems:
        _reject("invalid_value", problems, "Fix the defaults block.")
    return entries, block


async def _plan_asset_datapoints(store, cfg, snap, asset, connection, type_row,
                                 entries, defaults, actor, replace, stored,
                                 new_asset=False):
    """The asset_datapoints writes for ``entries`` (see set_asset_datapoints).
    ``stored``: the asset's latest own rows {id: row}. Returns a dict:
    writes, own_after, live_own, report, warnings, type_dps, checked (the
    ids the hook judged) and removed (own rows deleted)."""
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
    parsed, problems = parse_entries(entries, "asset", defaults)
    if problems:
        _reject("invalid_value", problems, "Fix every listed datapoint and retry.")
    assigned, generated_ids, problems = assign_datapoint_ids(
        parsed, "asset", pools=[live_own, type_dps, resolved], accepted=set(stored),
        named_elsewhere=set(live_own) | set(type_dps) | set(resolved))
    warnings, desired, deletions = [], {}, []
    for dp_id, result in assigned:
        if result["deleted"]:
            if dp_id in live_own:
                deletions.append(dp_id)
            elif dp_id in type_dps:
                warnings.append(f"datapoint {dp_id} comes from the type and has no own "
                                "row on this asset - nothing to remove (a type's "
                                "datapoint cannot be removed from one asset)")
            continue
        desired[dp_id] = result["columns"]
    if problems:
        _reject("invalid_value", problems, "Fix every listed datapoint and retry.")
    if replace:
        deletions += sorted(set(live_own) - set(desired) - set(deletions))

    # Rows after the write, for validation and the diff.
    columns = mr.row_columns("asset")
    own_after, rows_out = {k: dict(r) for k, r in live_own.items()}, {}
    for dp_id, entry_columns in desired.items():
        current = live_own.get(dp_id)
        if replace or current is None:
            row = mr.full_row(entry_columns, "asset")
        else:
            row = {c: current.get(c) for c in columns}
            for column, value in entry_columns.items():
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

    # The app's hook judges the rows this call writes; a row that stays as
    # stored is not judged again (a migrated row the app's rules would word
    # differently today does not block an edit of its neighbours).
    plain_connection = strip_platform(connection) if connection else None
    items = []
    for dp_id, row in rows_out.items():
        current = live_own.get(dp_id)
        if current is not None and not mr.row_diff(row, current, columns):
            continue
        merged = mr.merge_datapoint(type_dps.get(dp_id) or resolved.get(dp_id), row)
        context = datapoint_context("asset", dp_id, merged,
                                    asset_type_id=asset.get("asset_type_id"),
                                    asset=dict(asset), connection=plain_connection)
        items.append((dp_id, row, context))
    checked, problems, hook_warnings = await check_rows_async(
        cfg.validate_datapoint, items, "asset")
    if problems:
        _reject("validation_error", problems,
                "Fix every listed problem and retry (dry_run first).")
    warnings += hook_warnings
    for dp_id, row in checked.items():
        rows_out[dp_id] = own_after[dp_id] = row
        if dp_id not in type_dps and dp_id not in resolved and mr.empty(row.get("address")):
            warnings.append(f"datapoint {dp_id} has no address - nothing reads it")

    writes, added, changed, unchanged = [], [], [], 0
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
    # A removed own row is written with every datapoint column null: a
    # column a row leaves out carries over from the row before, so a later
    # partial write of the same key (a board form saving the recording)
    # would otherwise bring the removed deviation back.
    for dp_id in deletions:
        writes.append((ASSET_DATAPOINTS, _stamp(
            {"asset_id": asset_id, "datapoint_id": dp_id, **dict.fromkeys(columns)},
            actor, deleted=True)))
    report = {"added": sorted(added), "changed": sorted(changed),
              "removed": sorted(deletions), "unchanged": unchanged}
    if generated_ids:
        report["generated_ids"] = generated_ids
    return {"writes": writes, "own_after": own_after, "live_own": live_own,
            "report": report, "warnings": warnings, "type_dps": type_dps,
            "checked": set(checked), "removed": sorted(deletions),
            "listed": len(resolved)}


def _merged_list(type_dps, own_rows):
    return {dp_id: mr.merge_datapoint(type_dps.get(dp_id), own_rows.get(dp_id))
            for dp_id in set(type_dps) | set(own_rows)}


def _check_params(asset, type_dps, own_after, before=None):
    """Reject when the asset's list (type rows with its own rows over them)
    needs an address parameter the asset does not set, or holds a malformed
    placeholder. ``before`` -- ``(asset, type_dps, own_rows)`` as stored --
    limits the refusal to what the change adds: a datapoint that lacked a
    parameter before as well is a warning, returned."""
    merged = _merged_list(type_dps, own_after)
    params, _ = mr.parse_address_params(asset.get("address_params"))
    params = params or {}
    hint = (f"Set the missing parameters in address_params (e.g. {mr.ADDRESS_PARAMS_EXAMPLE}), "
            "or fix the addresses.")
    if before is None:
        problems = mr.check_address_params(merged, params)
        if problems:
            _reject("validation_error", problems, hint)
        return []
    before_asset, before_type, before_own = before
    before_params, _ = mr.parse_address_params(before_asset.get("address_params"))
    issues = mr.address_param_issues(merged, params)
    before_issues = mr.address_param_issues(_merged_list(before_type, before_own),
                                            before_params or {})
    new = {dp_id for dp_id, found in issues.items()
           if found - before_issues.get(dp_id, set())}
    if new:
        _reject("validation_error",
                mr.check_address_params({dp_id: merged[dp_id] for dp_id in new}, params),
                hint)
    old = sorted(issues)
    if not old:
        return []
    return ["the asset's list could not be resolved before this change either: "
            + "; ".join(mr.check_address_params({dp_id: merged[dp_id] for dp_id in old},
                                                params)[:3])]


async def _plan_asset_create(store, cfg, snap, fields, asset_id, datapoints, defaults,
                             actor, pending_connection=None):
    fields = _object(fields, "fields")
    given = _one_id(asset_id, fields, "asset_id")
    assets = await snap.rows(ASSETS)
    aid, _ = _entity_id(given, "asset", stored=_index(assets, "asset_id"))
    existing = _index(assets, "asset_id").get(aid)
    if existing is not None and not existing.get("deleted"):
        _reject("already_exists", [f"asset {aid} already exists"],
                "Use update_asset to change it.", asset=strip_platform(existing))
    _no_tree(fields)
    clean, ignored = _partition(fields, "asset_id", aid, ASSET_COLUMNS)
    name = _check_entity_name(cfg, clean.get("name"), "asset",
                              keep=(existing or {}).get("name"))
    clean["name"] = name
    problems = _coerce_asset(clean, cfg)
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
    # A revived id keeps its datapoint ids, whatever their shape (one read).
    stored = ({str(r.get("datapoint_id")): r
               for r in await snap.rows(ASSET_DATAPOINTS, asset_id=aid)}
              if existing is not None else {})
    planned = await _plan_asset_datapoints(
        store, cfg, snap, asset_row, connection, type_row, entries, block, actor,
        replace=True, stored=stored, new_asset=True)
    dp_writes, own_after, report = planned["writes"], planned["own_after"], planned["report"]
    type_dps = planned["type_dps"]
    warnings += planned["warnings"]
    _check_params(asset_row, type_dps, own_after)
    # What the asset collects from its type, which this call does not
    # write, judged with its connection and address parameters.
    items = {k: v for k, v in _asset_list(type_dps, own_after).items()
             if k not in planned["checked"]}
    new, old, truncated = await _judge_lists(
        cfg, [_list_case(asset_row, strip_platform(connection) if connection else None, items)])
    warnings += _list_verdict(new, old, truncated, what="creating the asset")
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
            "name": name, "connection": connection}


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
    types = await snap.rows(ASSET_TYPES)
    type_row = _index(types, "asset_type_id").get(str(row.get("asset_type_id")))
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
        "deviations": _deviations(type_row, type_dps, own_live),
        "asset": strip_platform(row),
        "connection": ({k: connection.get(k) for k in
                        ("connection_id", "name", "gateway_id", "enabled", "demo_mode",
                         "collect_interval", "deleted", *cfg.connection_columns)}
                       if connection is not None else None),
        "asset_type": ({**{k: type_row.get(k) for k in
                           ("asset_type_id", "name", "preset",
                            "preset_version", "deleted")},
                        **_preset_fields(type_row, _installed_presets(types))}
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
    if _is_elsewhere(store, connection):
        hint += (f" It is collected by {await _gateway_said(snap, connection)}: call the changing "
                 "tools with that gateway's device_key. When that gateway does not "
                 "answer, call them with this one's: the change is saved and that "
                 "gateway applies it when it is online; live_status and "
                 "resolved_datapoints here are what it wrote last.")
    return _finish(_ok("ok", hint, **response), warnings=warnings)


def _shown(column, value):
    """A column's value as an entry shows it (numbers as numbers, JSON as
    an object), None for an empty one."""
    if mr.empty(value):
        return None
    if column in mr.NUMBER_COLUMNS:
        return mr._number_from(value)
    if column == "demo_value":
        return mr.demo_value_from(value)
    if column in mr.JSON_COLUMNS:
        return mr.json_object(value) or value
    return value


def _deviations(type_row, type_dps, own_live):
    """Where the asset differs from its type, one entry per own row:
    ``kind`` "overrides" (it sets a column to something else than the type
    says), "same_as_type" (it sets nothing that differs: a redundant row, or
    only change_detection), "added" (a datapoint the type does not have) or
    "own" (the asset has no type: its rows are its whole list), and
    ``columns``, per column the row sets and that differs from the type,
    ``{"type": ..., "asset": ...}``: what the type says and what the asset
    collects (``values`` and ``protocol`` merged key by key, as the gateway
    merges them)."""
    typed = type_row is not None and not type_row.get("deleted")
    entries = []
    for own in own_live:
        dp_id = str(own.get("datapoint_id"))
        base = type_dps.get(dp_id) if typed else None
        merged = mr.merge_datapoint(base, own)
        columns = {}
        for column in mr.DATAPOINT_COLUMNS:
            if mr.empty(own.get(column)):
                continue
            theirs = (base or {}).get(column)
            if base is not None and mr.same_value(column, merged.get(column), theirs):
                continue
            columns[column] = {"type": _shown(column, theirs),
                               "asset": _shown(column, merged.get(column))}
        if not typed:
            kind = "own"
        elif base is None:
            kind = "added"
        else:
            kind = "overrides" if columns else "same_as_type"
        entries.append({"id": dp_id, "kind": kind, "columns": columns})
    return entries


def _asset_elsewhere(store, name, connection, effect, not_checked=(), dry_run=False,
                     verb="is"):
    """``applies_elsewhere`` (see ``_elsewhere``) of a change to the asset
    ``name`` whose connection another gateway applies, else None. An asset
    belongs to the project and reaches its gateway through its connection,
    so it is changed through any gateway; what that gateway collects for it
    shows only once that gateway is online."""
    if not _is_elsewhere(store, connection):
        return None
    return _elsewhere(
        store, [connection],
        f"asset {name!r} {verb} on connection {connection.get('name')!r} of "
        f"{_gateway_label(connection)}",
        f"{_gateway_names([connection])} {effect}",
        [*not_checked, _unchecked_result([connection])], dry_run=dry_run)


def _move_elsewhere(store, name, before, after, dry_run=False):
    """``applies_elsewhere`` of an asset that goes from the connection
    ``before`` to ``after`` (either may be None) when another gateway than
    this one stops or starts collecting it, else None."""
    others = [c for c in (before, after) if _is_elsewhere(store, c)]
    if not others:
        return None
    if _is_elsewhere(store, before) and _is_elsewhere(store, after) \
            and _gateway_key(before.get("gateway_id")) == _gateway_key(after.get("gateway_id")):
        return _elsewhere(
            store, [after],
            f"asset {name!r} moves from connection {before.get('name')!r} to "
            f"{after.get('name')!r}, both of {_gateway_label(after)}",
            f"{_gateway_names([after])} collects it through the new connection",
            [_unchecked_result([after])], dry_run=dry_run)
    def place(connection):
        if connection is None or connection.get("deleted"):
            return "no connection"
        owner = ("this gateway" if _on_this_gateway(store, connection)
                 else _gateway_label(connection))
        return f"connection {connection.get('name')!r} of {owner}"
    parts = []
    if _is_elsewhere(store, before):
        parts.append(f"{_gateway_names([before])} stops collecting it")
    if _is_elsewhere(store, after):
        parts.append(f"{_gateway_names([after])} starts collecting it")
    return _elsewhere(
        store, others,
        f"asset {name!r} moves from {place(before)} to {place(after)}",
        " and ".join(parts), [_unchecked_result(others)], dry_run=dry_run)


@_guarded
async def create_asset(store, cfg, fields=None, asset_id=None, datapoints=None,
                       defaults=None, dry_run=False, configured_by=None):
    dry_run = _bool_param(dry_run, "dry_run")
    actor = _actor(configured_by)
    snap = _Snapshot(store)
    plan = await _plan_asset_create(store, cfg, snap, fields, asset_id, datapoints,
                                    defaults, actor)
    # An asset may go on a connection of another gateway (it belongs to the
    # project); that gateway starts collecting it when it is online.
    elsewhere = _asset_elsewhere(store, plan["name"], plan["connection"],
                                 "starts collecting it", dry_run=dry_run, verb="goes")
    elsewhere = await _named(snap, elsewhere)
    extra = {"applies_elsewhere": elsewhere} if elsewhere else {}
    if dry_run:
        hint = ("Valid - nothing was written. Show this to the user, then re-call "
                "with dry_run=false to apply.")
        return _finish(_ok("dry_run", _elsewhere_hint(hint, elsewhere) if elsewhere else hint,
                           changed=True, asset_id=plan["id"], datapoints=plan["datapoints"],
                           would_write=_preview(plan["writes"]), **extra),
                       warnings=plan["warnings"], ignored=plan["ignored"])
    summary, failure = await _apply(store, actor, plan["writes"],
                                    f"created asset {plan['name']!r}",
                                    f"created asset '{plan['name']}'", elsewhere=elsewhere)
    if failure:
        return failure
    hint = "Created. Call get_asset in ~15 seconds: live_status online means data is flowing."
    return _finish(_done("applied", _elsewhere_hint("Created.", elsewhere) if elsewhere else hint,
                         summary, created=True, asset_id=plan["id"], applied=plan["row"],
                         datapoints=plan["datapoints"], **extra),
                   warnings=plan["warnings"], ignored=plan["ignored"])


async def _asset_change_check(cfg, snap, existing, row, connection, type_row, connections,
                              changed):
    """An asset gets another type, another connection or other address
    parameters: its list as the gateway will collect it (the type's rows,
    its own rows over them, parameters filled, the connection's driver)
    must resolve and pass the app's hook. What failed before as well is a
    warning. Reads: the asset's own rows, and the datapoint rows of the old
    and of the new type (one read each)."""
    aid = str(existing.get("asset_id"))
    own_live = {str(r.get("datapoint_id")): r
                for r in _live(await snap.rows(ASSET_DATAPOINTS, asset_id=aid))}
    before_type = _index(await snap.rows(ASSET_TYPES), "asset_type_id").get(
        str(existing.get("asset_type_id")))
    type_after = await _type_rows(snap, type_row)
    type_before = await _type_rows(snap, before_type)
    before = strip_platform(existing)
    after = {**before, **row, "asset_id": aid}
    warnings = []
    if "asset_type_id" in changed:
        problems, twins = _case_collisions(list(type_after), [(after, own_live)])
        if problems:
            _reject("invalid_value", problems,
                    "Give the type datapoint the asset's id exactly as stored, or change "
                    "the asset's own rows (set_asset_datapoints) before it gets the type.")
        warnings += twins
    if set(changed) & {"asset_type_id", "address_params"}:
        warnings += _check_params(after, type_after, own_live,
                                  before=(before, type_before, own_live))
    before_connection = connections.get(str(existing.get("connection_id")))
    new, old, truncated = await _judge_lists(cfg, [_list_case(
        after, strip_platform(connection) if connection else None,
        _asset_list(type_after, own_live), before,
        strip_platform(before_connection) if before_connection else None,
        _asset_list(type_before, own_live))])
    return warnings + _list_verdict(new, old, truncated, what="this change of the asset")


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
    _check_expected(expected_tsp, existing, "get_asset")
    _no_tree(changes)
    clean, ignored = _partition(changes, "asset_id", aid, ASSET_COLUMNS)
    if not clean:
        return _finish(_ok("no_change", "Every field you sent was a protected echo - "
                           "nothing to change.", changed=False), ignored=ignored)
    warnings = []
    if "name" in clean:
        clean["name"] = _check_entity_name(cfg, clean["name"], "asset",
                                           keep=existing.get("name"))
        if clean["name"] != (existing.get("name") or "").strip():
            warnings += await _asset_name_check(cfg, snap, clean["name"], aid)
    problems = _coerce_asset(clean, cfg)
    if problems:
        raise _Reject(_finish(_rejected("invalid_value", problems, "Fix the listed values."),
                              ignored=ignored))
    problems = _secret_scan({k: v for k, v in clean.items() if k != "address_params"})
    if problems:
        raise _Reject(_finish(_rejected("secret_rejected", problems, SECRET_HINT),
                              ignored=ignored))
    candidate = {c: existing.get(c) for c in ASSET_COLUMNS}
    candidate.update(clean)
    check = tuple(c for c in ("connection_id", "asset_type_id") if c in clean)
    connection, type_row, ref_warnings = await _resolve_refs(
        store, cfg, snap, candidate, aid, check=check)
    warnings += ref_warnings
    if "connection_id" in clean and mr.empty(candidate.get("connection_id")):
        warnings.append("without a connection nothing collects the asset; its "
                        "gateway marks its resolved datapoints deleted")
    row = {c: candidate.get(c) for c in ASSET_COLUMNS}
    changed = mr.row_diff(row, existing, ASSET_COLUMNS)
    if set(changed) & {"asset_type_id", "address_params", "connection_id"}:
        warnings += await _asset_change_check(cfg, snap, existing, row, connection, type_row,
                                              connections, changed)
    if not changed:
        return _finish(_ok("no_change", "The asset is already configured this way - "
                           "nothing was written.", changed=False),
                       warnings=warnings, ignored=ignored)
    payload = _stamp({c: row.get(c) for c in changed} | {"asset_id": aid}, actor)
    name = row.get("name") or existing.get("name")
    # The asset's connection, before and after, may be another gateway's:
    # the change is saved all the same, and that gateway applies it when it
    # is online (a move between two gateways: one lets go, the other takes
    # over, as when a board form saves the row).
    before_connection = connections.get(str(existing.get("connection_id")))
    if "connection_id" in changed:
        elsewhere = _move_elsewhere(store, name, before_connection, connection,
                                    dry_run=dry_run)
    else:
        elsewhere = _asset_elsewhere(store, name, before_connection,
                                     "applies it to what it collects", dry_run=dry_run)
    elsewhere = await _named(snap, elsewhere)
    extra = {"applies_elsewhere": elsewhere} if elsewhere else {}
    if dry_run:
        hint = ("Valid - nothing was written. Show the user the change, then re-call "
                "with dry_run=false.")
        return _finish(_ok("dry_run", _elsewhere_hint(hint, elsewhere) if elsewhere else hint,
                           changed=True, changed_fields=changed,
                           would_write=_preview([(ASSETS, payload)])[0]["row"], **extra),
                       warnings=warnings, ignored=ignored)
    text = ", ".join(f"{c} {v['from']!r} -> {v['to']!r}" for c, v in sorted(changed.items()))
    summary, failure = await _apply(store, actor, [(ASSETS, payload)],
                                    f"updated asset {name!r}: {text}",
                                    f"updated asset '{name}': {text}", elsewhere=elsewhere)
    if failure:
        return failure
    hint = "Updated. Verify with get_asset in ~15 seconds."
    return _finish(_done("applied", _elsewhere_hint("Saved.", elsewhere) if elsewhere else hint,
                         summary, updated=True, asset_id=aid, changed_fields=changed,
                         previous=strip_platform(existing), **extra),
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
    type_row = _index(await snap.rows(ASSET_TYPES), "asset_type_id").get(
        str(existing.get("asset_type_id")))
    entries, block = _parse_datapoint_list(datapoints, defaults)
    stored = {str(r.get("datapoint_id")): r
              for r in await snap.rows(ASSET_DATAPOINTS, asset_id=aid)}
    planned = await _plan_asset_datapoints(
        store, cfg, snap, dict(existing), connection, type_row, entries, block, actor,
        replace, stored)
    writes, own_after, report = planned["writes"], planned["own_after"], planned["report"]
    type_dps, live_own = planned["type_dps"], planned["live_own"]
    warnings = planned["warnings"]
    warnings += _check_params(existing, type_dps, own_after,
                              before=(existing, type_dps, live_own))
    # An own row removed over a type's datapoint brings the type's row
    # back: judge what the asset collects then.
    uncovered = [dp_id for dp_id in planned["removed"] if dp_id in type_dps]
    if uncovered:
        after = _asset_list(type_dps, own_after)
        before = _asset_list(type_dps, live_own)
        plain, plain_connection = strip_platform(existing), \
            (strip_platform(connection) if connection else None)
        new, old, truncated = await _judge_lists(cfg, [_list_case(
            plain, plain_connection, {k: after[k] for k in uncovered},
            plain, plain_connection, before)])
        warnings += _list_verdict(new, old, truncated, what="removing the own rows")
    if not writes:
        return _finish(_ok("no_change", "The asset's datapoints already say this - "
                           "nothing was written.", changed=False, asset_id=aid,
                           datapoints=report), warnings=warnings)
    name = existing.get("name")
    # The asset's connection may be another gateway's. The datapoints that
    # gateway found on the device are known only as it listed them when it
    # last ran (resolved_datapoints): the entries were matched against that
    # list, and the response says so.
    elsewhere = None
    if _is_elsewhere(store, connection):
        listed = planned["listed"]
        elsewhere = _asset_elsewhere(
            store, name, connection, "resolves the asset's list again",
            [f"what {_gateway_names([connection])} finds on the device: the entries "
             f"were matched against the datapoint list it wrote when it last ran "
             f"({listed} datapoint(s)), which may differ when it is online again"],
            dry_run=dry_run)
    elsewhere = await _named(snap, elsewhere)
    extra = {"applies_elsewhere": elsewhere} if elsewhere else {}
    if dry_run:
        hint = ("Valid - nothing was written. Show the user the changes, then re-call "
                "with dry_run=false.")
        return _finish(_ok("dry_run", _elsewhere_hint(hint, elsewhere) if elsewhere else hint,
                           changed=True, asset_id=aid, datapoints=report,
                           would_write=_preview(writes), **extra), warnings=warnings)
    summary, failure = await _apply(store, actor, writes,
                                    f"changed the datapoints of asset {name!r}",
                                    f"changed the datapoints of asset '{name}'",
                                    elsewhere=elsewhere)
    if failure:
        return failure
    hint = ("Saved. The gateway resolves the asset's list again; verify with get_asset "
            "in ~15 seconds.")
    return _finish(_done("applied", _elsewhere_hint("Saved.", elsewhere) if elsewhere else hint,
                         summary, asset_id=aid, datapoints=report, **extra),
                   warnings=warnings)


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
    _check_expected(expected_tsp, existing, "get_asset")
    own = _live(await snap.rows(ASSET_DATAPOINTS, asset_id=aid))
    writes = [(ASSETS, _stamp({"asset_id": aid}, actor, deleted=True))]
    writes += [(ASSET_DATAPOINTS, _stamp({"asset_id": aid,
                                          "datapoint_id": r.get("datapoint_id")},
                                         actor, deleted=True)) for r in own]
    previous = strip_platform(existing)
    previous_datapoints = [mr.row_to_entry(r, "asset") for r in own]
    # An asset on a connection of another gateway is deleted here too: that
    # gateway stops collecting it when it is online (an asset deleted while
    # its gateway was not running is cleaned up at its next start).
    elsewhere = _asset_elsewhere(
        store, existing.get("name"), connection,
        "stops collecting it and marks its resolved datapoints and its state deleted",
        dry_run=dry_run)
    elsewhere = await _named(snap, elsewhere)
    extra = {"applies_elsewhere": elsewhere} if elsewhere else {}
    if dry_run:
        hint = (f"Would delete asset {existing.get('name')!r} and its {len(own)} own "
                "datapoint row(s); its readings stay. Confirm with the user, then "
                "re-call with dry_run=false.")
        return _ok("dry_run", _elsewhere_hint(hint, elsewhere) if elsewhere else hint,
                   changed=True, previous=previous,
                   previous_datapoints=previous_datapoints, **extra)
    summary, failure = await _apply(store, actor, writes,
                                    f"deleted asset {existing.get('name')!r}",
                                    f"deleted asset '{existing.get('name')}'",
                                    elsewhere=elsewhere)
    if failure:
        return failure
    undo = ("To undo, call create_asset with 'previous' as fields, the same asset_id "
            "and previous_datapoints.")
    hint = ("Deleted: the gateway stops collecting it; its readings stay and the name "
            "can be reused. " + undo)
    if elsewhere:
        hint = _elsewhere_hint("Deleted; its readings stay and the name can be reused.",
                               elsewhere) + " " + undo
    return _done("deleted", hint, summary, asset_id=aid, previous=previous,
                 previous_datapoints=previous_datapoints, **extra)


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
    "copy_type": (copy_type, ("asset_type_id", "name", "description", "dry_run",
                              "configured_by"), True),
    "export_type": (export_type, ("asset_type_id",), False),
    # import_type takes cfg.lock itself (write_preset_type does too)
    "import_type": (import_type, ("file", "dry_run", "confirm", "configured_by",
                                  "namespace", "key"), False),
    # 3.4, registered only with an export namespace (FILE_TOPICS); writes no
    # table, so it needs no lock
    "export_type_file": (export_type_file, ("asset_type_id",), False),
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


def _same_preset(row, name):
    """Whether a type row is a live, own type of the preset ``name``."""
    return (row is not None and not row.get("deleted") and mr.is_preset_row(row)
            and str(row.get("preset")).strip() == name)


def _older_than_stored(tid, name, version, stored_version):
    return _ok("no_change",
               f"The project has version {stored_version!r} of the preset {name!r} "
               f"already; version {version!r} is older and was not loaded (a gateway or "
               "an app on an older release). Nothing was written.",
               changed=False, asset_type_id=tid, preset=name, preset_version=version,
               stored_preset_version=stored_version, older_version=True)


def _outdated_copies(types, name, version):
    """The live copies of the preset ``name`` made from a version older
    than ``version`` (they stay as they are)."""
    copies = [{"asset_type_id": t.get("asset_type_id"), "name": t.get("name"),
               "preset_version": t.get("preset_version")}
              for t in _live(types) if mr.is_preset_copy(t)
              and str(t.get("preset")).strip() == name
              and mr.compare_versions(version, t.get("preset_version")) > 0]
    return sorted(copies, key=lambda c: str(c["name"] or ""))[:FAILING_ASSETS_CAP]


async def write_preset_type(store, cfg, document, preset, preset_version,
                            dry_run=False, configured_by="preset"):
    """The seam for the app's own code: load one type of a preset (fixed
    id, ``preset`` and ``preset_version`` set). The RPC tools never write or
    change a preset's own rows. Returns the put_type response plus
    ``preset``, ``preset_version``, ``stored_preset_version`` and
    ``outdated_copies``; never raises.

    * The same version again writes only what differs from the stored rows
      (nothing, normally; what a load that stopped midway left out).
    * A newer version replaces the type's datapoint rows (added, changed,
      and removed ones as ``deleted`` rows), the type row with the version
      last. Assets on the preset's type follow it; a version that would
      break one is refused like put_type's change, with the reach.
    * An older version than the stored one is ignored (``no_change``,
      ``older_version: true``): a gateway on an older release must not take
      the project back.
    * Copies of the preset (types users made with copy_type) are never
      touched."""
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
        name, version = preset.strip(), str(preset_version).strip()
        given = str(parsed.get("id") or parsed.get("asset_type_id")).strip()
        parsed = {k: v for k, v in parsed.items() if k not in PRESET_COLUMNS}
        actor, notes = configured_by, []
        if actor in mr.USER_WRITERS:
            # "agent" and "board" mark a user's copy of a preset; the
            # preset's own rows would turn into a copy anyone may change.
            notes.append(f"configured_by {actor!r} marks a user's type; the preset's "
                         "rows were written with configured_by 'preset'")
            actor = "preset"
        async with cfg.lock:
            snap = _Snapshot(store)
            types = await snap.rows(ASSET_TYPES)
            by_id = _index(types, "asset_type_id")
            stored = by_id.get(given) or by_id.get(given.lower())
            stored_version = None
            if _same_preset(stored, name):
                stored_version = str(stored.get("preset_version") or "").strip()
                if mr.compare_versions(version, stored_version) < 0:
                    return _older_than_stored(stored.get("asset_type_id"), name, version,
                                              stored_version)
            elif stored is not None and not stored.get("deleted") \
                    and mr.is_preset_row(stored):
                notes.append(f"type {given} belonged to the preset {stored.get('preset')!r}; "
                             f"it now belongs to {name!r}")

            async def before_write(plan):
                rows, err = await store.read(ASSET_TYPES, asset_type_id=plan["id"])
                current = rows[-1] if rows and err is None else None
                if _same_preset(current, name) and mr.compare_versions(
                        version, current.get("preset_version")) < 0:
                    return _older_than_stored(plan["id"], name, version,
                                              str(current.get("preset_version")).strip())
                return None

            try:
                response = await _put_type(store, cfg, parsed, None, None, dry_run, actor,
                                           preset=(name, version), snap=snap,
                                           before_write=before_write)
            except _Reject as r:
                response = r.response
        if response.get("older_version"):
            return response
        response["preset"], response["preset_version"] = name, version
        response["stored_preset_version"] = stored_version
        if response.get("ok"):
            response["outdated_copies"] = _outdated_copies(types, name, version)
            if stored_version is not None and response.get("changed") \
                    and mr.compare_versions(version, stored_version) == 0:
                notes.append(f"the stored rows of {name!r} {version!r} differed from the "
                             "document (a load that stopped midway, or a document changed "
                             "without a new version): they were written again")
        if notes:
            response["warnings"] = response.get("warnings", []) + notes
        return response
    except _Reject as r:
        return r.response
