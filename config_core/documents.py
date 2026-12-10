"""Datapoint documents without a store: the rules of ``put_type`` and
``set_asset_datapoints`` as plain functions.

An app checks a type document or an asset's datapoint list before anything
is written (its validation RPC, its documentation examples) with
:func:`parse_datapoint_document`; the tools themselves go through the same
functions (:func:`parse_entries`, :func:`assign_datapoint_ids`,
:func:`datapoint_context`, :func:`check_rows_async`), so what passes here is
what the tools accept for a type or an asset that has nothing stored yet.

What a store adds, and this module cannot know: the datapoints a type or an
asset has already (a document without ids matches them by name, and their
ids are kept in any shape -- pass them as ``known_ids``), whether a name or
id is taken by another type, and the address parameters of the assets that
use a type.
"""

import difflib
from dataclasses import dataclass, field

from . import model_rows as mr
from .handlers import _run_hook, _run_hook_sync

# What a type document may say at its top level.
TYPE_DOCUMENT_KEYS = (
    "id", "asset_type_id", "name", "description",
    "defaults", "datapoints", "preset", "preset_version",
)
# Keys of a type hierarchy, which the asset model does not have: refused
# with the way to go instead.
_HIERARCHY_KEYS = ("parent", "parent_type_id")
NO_DERIVED_TYPES = ("asset types do not derive from each other - to start from a "
                    "type, copy it: read it with get_type, leave out id, give it a "
                    "new name and write it with put_type")
# What an asset's datapoint list may say when it is a mapping.
LIST_DOCUMENT_KEYS = ("defaults", "datapoints")
LEVELS = ("type", "asset")
# The most datapoints one type document or one asset list may hold.
MAX_DATAPOINTS = 1000


@dataclass
class DatapointDocument:
    """The result of :func:`parse_datapoint_document`.

    - ``kind``: ``"type"`` or ``"asset"``.
    - ``rows``: one full row per datapoint without problems, in document
      order: ``datapoint_id`` and every datapoint column of the level
      (``name`` ... ``protocol``, plus ``change_detection`` on an asset),
      None where the entry sets nothing, ``protocol`` a dict -- the row
      ``put_type`` writes (after the app's hook, if one was given).
    - ``problems``: what the tools would refuse, each naming the datapoint
      (``datapoint <id or name or #n>: ...``) or the document key.
    - ``warnings``: what the tools would write with a warning.
    - ``generated_ids``: ``{name: id}`` of the ids made from names.
    - ``header``: the top-level keys of a type document as given (``id``,
      ``name``, ``description``); ``{}`` for an asset list.
    - ``defaults``: the parsed ``defaults`` block.
    - ``sources``: ``{datapoint_id: the entry as written}``, for checks an
      app makes on the raw text (an unquoted YAML number, say).
    - ``deleted``: ids of asset entries with ``deleted: true`` (an edit of
      ``set_asset_datapoints``, not part of a list); never in ``rows``.
    """

    kind: str
    rows: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    generated_ids: dict = field(default_factory=dict)
    header: dict = field(default_factory=dict)
    defaults: dict = field(default_factory=dict)
    sources: dict = field(default_factory=dict)
    deleted: list = field(default_factory=list)

    @property
    def ok(self):
        return not self.problems


# ---------------------------------------------------------------- the header


def document_key_problems(parsed, kind):
    """Problems of the top-level keys of a type document (``kind`` "type")
    or of an asset's ``{defaults, datapoints}`` mapping (``kind`` "asset")."""
    allowed = TYPE_DOCUMENT_KEYS if kind == "type" else LIST_DOCUMENT_KEYS
    noun = "a type document" if kind == "type" else "a datapoint list"
    problems = []
    for key in sorted(k for k in parsed if k not in allowed):
        if kind == "type" and key in _HIERARCHY_KEYS:
            problems.append(f"{key}: {NO_DERIVED_TYPES}")
        elif key in ("driver", "protocol"):
            problems.append(f"{key}: {'a type' if kind == 'type' else 'a datapoint list'} "
                            "names no protocol - the connection decides the driver")
        else:
            close = difflib.get_close_matches(key, allowed, n=1, cutoff=0.6)
            problems.append(f"{key!r} is not a key of {noun}"
                            + (f" - did you mean {close[0]!r}?" if close else ""))
    return problems


def type_name_problem(name):
    """(name, problem): a type's name stripped, or the problem with it (one
    line, at most ``TYPE_NAME_MAX`` characters)."""
    if not isinstance(name, str) or not name.strip():
        return None, "the type needs a name"
    name = name.strip()
    if len(name) > mr.TYPE_NAME_MAX or "\n" in name or "\r" in name:
        return None, (f"type name {name[:40]!r}... is invalid: one line, at most "
                      f"{mr.TYPE_NAME_MAX} characters")
    return name, None


def _kind_of(parsed, level):
    if level in LEVELS:
        return level
    if isinstance(parsed, dict) and any(str(k) not in LIST_DOCUMENT_KEYS for k in parsed):
        return "type"
    return "asset"


def read_document(document, level=None, defaults=None):
    """Split a document into its parts without judging the entries.

    Returns ``(kind, header, entries, defaults_block, problems, warnings)``.
    ``document`` is YAML text, JSON text or a parsed object: a type document,
    an asset's ``{defaults, datapoints}`` mapping or a bare list of entries.
    ``level`` forces the kind; without it a mapping with keys other than
    ``defaults`` and ``datapoints`` is a type. ``defaults`` is a separate
    defaults block (``set_asset_datapoints``' parameter of that name)."""
    parsed, problem = mr.parse_document(document)
    kind = _kind_of(parsed, level)
    if problem:
        return kind, {}, [], None, [problem], []
    header, problems, warnings = {}, [], []
    entries = parsed
    if isinstance(parsed, dict):
        parsed = {str(k): v for k, v in parsed.items()}
        problems += document_key_problems(parsed, kind)
        if "datapoints" not in parsed:
            problems.append(
                "datapoints is required - the document is the whole type, and "
                "datapoints left out are deleted (write [] for a type without any)"
                if kind == "type" else "datapoints is required (a list of entries)")
        if kind == "type":
            if parsed.get("id") not in (None, "") and \
                    parsed.get("asset_type_id") not in (None, "") and \
                    str(parsed["id"]) != str(parsed["asset_type_id"]):
                problems.append("id and asset_type_id disagree")
            name, name_problem = type_name_problem(parsed.get("name"))
            if name_problem:
                problems.append(name_problem)
            header = {"name": name}
            value = parsed.get("id") if parsed.get("id") not in (None, "") \
                else parsed.get("asset_type_id")
            if value not in (None, ""):
                header["id"] = value
            if parsed.get("description") is not None:
                description = parsed["description"]
                header["description"] = description if isinstance(description, str) \
                    else str(description)
            if not mr.empty(parsed.get("preset")) or not mr.empty(parsed.get("preset_version")):
                warnings.append("preset and preset_version are written by the app "
                                "(write_preset_type) and by copy_type on a copy; put_type "
                                "keeps a copy's as they are and refuses any other")
        if parsed.get("defaults") is not None and defaults is not None:
            problems.append("defaults is given twice")
        if defaults is None:
            defaults = parsed.get("defaults")
        entries = parsed.get("datapoints")
        if entries is None:
            entries = []
    if not isinstance(entries, list):
        problems.append("datapoints must be a list of entries")
        entries = []
    if len(entries) > MAX_DATAPOINTS:
        problems.append(f"{len(entries)} datapoints (limit {MAX_DATAPOINTS})")
        entries = []
    if isinstance(defaults, str):
        defaults, problem = mr.parse_document(defaults)
        if problem:
            problems.append(f"defaults: {problem}")
            defaults = None
    return kind, header, entries, defaults, problems, warnings


# ---------------------------------------------------------------- entries


def _label(entry, index):
    label = None
    if isinstance(entry, dict):
        label = entry.get("id") or entry.get("datapoint_id") or entry.get("name")
    return label or f"#{index + 1}"


def parse_entries(entries, level, defaults):
    """(parsed, problems): every entry through ``model_rows.parse_entry``
    with ``defaults`` (a parsed block) filled in. ``parsed`` holds the
    entries without problems, each ``{"id", "deleted", "columns", "label",
    "entry"}``; a problem names the entry by its id, its name or its
    position."""
    parsed, problems = [], []
    for index, entry in enumerate(entries):
        result, entry_problems = mr.parse_entry(entry, level=level, defaults=defaults)
        label = _label(entry, index)
        problems += [f"datapoint {label}: {p}" for p in entry_problems]
        if result is not None and not entry_problems:
            result["label"] = label
            result["entry"] = entry
            parsed.append(result)
    return parsed, problems


def _names(rows):
    names = {}
    for datapoint_id, row in rows.items():
        names.setdefault(str((row or {}).get("name") or "").strip(), []).append(datapoint_id)
    return names


def assign_datapoint_ids(parsed, level, pools=(), accepted=(), named_elsewhere=()):
    """Give every parsed entry its datapoint id. Returns ``(assigned,
    generated_ids, problems)``; ``assigned`` is a list of ``(id, entry)``.

    - ``pools``: ``{datapoint_id: row}`` mappings of the datapoints that
      exist, in the order an entry without an id is matched by its exact
      name (a type: its own rows; an asset: its own rows, its type's, the
      discovered ones). Their ids are taken.
    - ``accepted``: ids accepted as they are although they do not match
      ``EXPLICIT_DATAPOINT_ID_PATTERN`` (the pools' ids, and stored rows that were
      deleted), e.g. a migrated datapoint's old tag name.
    - ``named_elsewhere``: ids whose name comes from another row (the
      type's, on an asset), so the entry may leave the name out.

    The rules: an entry without an id that names exactly one datapoint of a
    pool is that datapoint; otherwise its id is made from the name
    (``datapoint_id_from_name``, lower case), never one that is taken in any
    case. An explicit id that is not accepted must match
    ``EXPLICIT_DATAPOINT_ID_PATTERN`` (upper case allowed since 3.1) and may
    not differ only in case from an existing one or from another id of the
    same list. An id is given once. A type datapoint without a name is named
    by its id; an asset's datapoint that only the asset has needs a name.
    """
    known = set()
    for pool in pools:
        known |= set(pool)
    accepted = set(accepted) | known
    folded = {}
    for datapoint_id in known:
        folded.setdefault(datapoint_id.casefold(), datapoint_id)
    names = [_names(pool) for pool in pools]
    used, generated, assigned, problems = set(), {}, [], []
    # The new ids of this list so far (made or explicit, not accepted ones),
    # by their case-folded form: two new ids that differ only in case would be
    # two datapoints that read alike. Accepted ids stay out, so nothing 3.0
    # accepted is refused (its new ids were all lower case).
    used_folded = {}
    for result in parsed:
        columns, datapoint_id, label = result["columns"], result["id"], result["label"]
        name_value = str(columns.get("name") or "").strip()
        new_id = datapoint_id is None or datapoint_id not in accepted
        if datapoint_id is None:
            if not name_value:
                problems.append(f"datapoint {label}: needs a name (or an id)")
                continue
            for pool in names:
                candidates = [c for c in pool.get(name_value, []) if c not in used]
                if len(candidates) == 1:
                    datapoint_id = candidates[0]
                    break
            if datapoint_id is None:
                datapoint_id = mr.datapoint_id_from_name(name_value, known | used)
                generated[name_value] = datapoint_id
        elif datapoint_id not in accepted:
            if not mr.is_explicit_datapoint_id(datapoint_id):
                problems.append(f"datapoint id {datapoint_id!r} is invalid: a new id must "
                                f"match {mr.EXPLICIT_DATAPOINT_ID_PATTERN} (letters, "
                                "digits and underscores)")
                continue
            existing = folded.get(datapoint_id.casefold())
            if existing is not None:
                problems.append(
                    f"datapoint id {datapoint_id!r} differs from the existing datapoint "
                    f"{existing!r} only in case - give {existing!r} to change that "
                    "datapoint, or choose another id")
                continue
            twin = used_folded.get(datapoint_id.casefold())
            if twin is not None and twin != datapoint_id:
                problems.append(
                    f"datapoint id {datapoint_id!r} differs from {twin!r} in the same "
                    "list only in case - ids are compared without regard to case")
                continue
        if datapoint_id in used:
            problems.append(f"datapoint id {datapoint_id!r} is given twice")
            continue
        used.add(datapoint_id)
        if new_id:
            used_folded.setdefault(datapoint_id.casefold(), datapoint_id)
        if not result["deleted"] and mr.empty(columns.get("name")) \
                and datapoint_id not in named_elsewhere:
            if level == "type":
                columns["name"] = datapoint_id
            else:
                problems.append(f"datapoint {datapoint_id}: a datapoint only this asset "
                                "has needs a name")
                continue
        assigned.append((datapoint_id, result))
    return assigned, generated, problems


# ---------------------------------------------------------------- the hook


def datapoint_context(level, datapoint_id, merged, asset_type_id=None, asset=None,
                      connection=None, inherited=False):
    """The ``context`` the app's ``validate_datapoint`` hook gets.

    ``level`` "type" or "asset"; ``merged`` the row as the gateway merges it
    (an asset's row over the type's datapoint, not yet filled); ``asset``
    the asset row (its ``address_params`` fill ``resolved``); ``connection``
    the connection row (its ``driver`` is ``driver``); ``inherited`` True
    when the datapoint comes from the asset's type and the call does not
    write it (``merged`` then holds the asset's own row over the type's, and
    the hook's returned row is not written). ``resolved`` is ``merged`` with
    the asset's address parameters filled in as the gateway's resolver fills
    them, or None on a type, without an asset, or when a parameter is
    missing or malformed (the tools report that themselves)."""
    asset_level = level == "asset"
    resolved = None
    if asset_level and asset is not None:
        params, _ = mr.parse_address_params(asset.get("address_params"))
        params = params or {}
        resolved, _ = mr.fill_address_params(datapoint_id, merged, params)
    return {
        "level": level,
        "datapoint_id": datapoint_id,
        "driver": (connection or {}).get("driver") if asset_level else None,
        "connection": connection if asset_level else None,
        "asset_type_id": asset_type_id,
        "asset": asset if asset_level else None,
        "merged": merged,
        "inherited": bool(inherited),
        "resolved": resolved,
    }


def row_from_hook(value, level, datapoint_id, problems):
    """The row to write from what the hook returned: the level's columns
    only; another column is an app bug and a problem."""
    allowed = mr.row_columns(level)
    extra = sorted(k for k in value if k not in allowed and k != "datapoint_id")
    if extra:
        problems.append(f"datapoint {datapoint_id}: the app's datapoint validation returned "
                        f"unknown column(s) {', '.join(extra)}")
    row = {c: value.get(c) for c in allowed}
    if isinstance(row.get("protocol"), dict):
        row["protocol"] = mr.clean_protocol(row["protocol"])
    return row


def _judged(datapoint_id, value, hook_problems, level, out, problems, warnings):
    if hook_problems:
        problems += [f"datapoint {datapoint_id}: {p}" for p in hook_problems]
        return
    found = []
    row = row_from_hook(value, level, datapoint_id, found)
    _, malformed = mr.datapoint_placeholders(datapoint_id, row)
    found += malformed
    problems += found
    warnings += [f"datapoint {datapoint_id}: {w}" for w in mr.suspicious_protocol_keys(row)]
    if not found:
        out[datapoint_id] = row


async def check_rows_async(hook, items, level):
    """Run the app's ``validate_datapoint`` over rows to be written.

    ``items`` is a list of ``(datapoint_id, row, context)``. Returns
    ``(rows, problems, warnings)``: ``rows`` ``{datapoint_id: row}`` holds
    the hook's (normalized) row for every datapoint without problems; a
    problem is prefixed ``datapoint <id>: ``; a malformed ``{name}``
    placeholder is a problem, a protocol key that looks like a misspelt core
    key a warning. Without a hook the rows pass as they are."""
    out, problems, warnings = {}, [], []
    for datapoint_id, row, context in items:
        if hook is None:
            value, hook_problems = dict(row), []
        else:
            value, hook_problems = await _run_hook(hook, dict(row), context,
                                                   what="datapoint validation")
        _judged(datapoint_id, value, hook_problems, level, out, problems, warnings)
    return out, problems, warnings


def check_rows(hook, items, level):
    """:func:`check_rows_async` for a synchronous hook."""
    out, problems, warnings = {}, [], []
    for datapoint_id, row, context in items:
        if hook is None:
            value, hook_problems = dict(row), []
        else:
            value, hook_problems = _run_hook_sync(hook, dict(row), context,
                                                  what="datapoint validation")
        _judged(datapoint_id, value, hook_problems, level, out, problems, warnings)
    return out, problems, warnings


# ---------------------------------------------------------------- the API


def _prepare(document, level, defaults, known_ids, connection, asset, asset_type_id):
    if level is not None and level not in LEVELS:
        return DatapointDocument(kind="asset", problems=["level must be \"type\" or \"asset\""]), []
    kind, header, entries, block, problems, warnings = read_document(document, level, defaults)
    doc = DatapointDocument(kind=kind, header=header, problems=problems, warnings=warnings)
    parsed_defaults, defaults_problems = mr.parse_defaults(block, level=kind)
    if defaults_problems:
        doc.problems += defaults_problems
        return doc, []
    doc.defaults = parsed_defaults
    parsed, entry_problems = parse_entries(entries, kind, parsed_defaults)
    doc.problems += entry_problems
    known = {str(k): {} for k in known_ids or ()}
    assigned, doc.generated_ids, id_problems = assign_datapoint_ids(
        parsed, kind, pools=[known], named_elsewhere=set(known))
    doc.problems += id_problems
    items = []
    type_id = asset_type_id if asset_type_id is not None else header.get("id")
    for datapoint_id, result in assigned:
        doc.sources[datapoint_id] = result["entry"]
        if result["deleted"]:
            doc.deleted.append(datapoint_id)
            continue
        row = mr.full_row(result["columns"], kind)
        context = datapoint_context(kind, datapoint_id, mr.merge_datapoint(None, row),
                                    asset_type_id=type_id, asset=asset,
                                    connection=connection)
        items.append((datapoint_id, row, context))
    return doc, items


def _complete(doc, items, out, problems, warnings):
    doc.problems += problems
    doc.warnings += warnings
    doc.rows = [{"datapoint_id": datapoint_id, **out[datapoint_id]}
                for datapoint_id, _row, _context in items if datapoint_id in out]
    return doc


def parse_datapoint_document(document, level=None, *, defaults=None, known_ids=(),
                             validate_datapoint=None, connection=None, asset=None,
                             asset_type_id=None):
    """Parse a type document or an asset's datapoint list with the rules of
    ``put_type`` and ``set_asset_datapoints``, without a store.

    - ``document``: YAML text, JSON text or a parsed object -- a type
      document, an asset's ``{defaults, datapoints}`` mapping or a bare list.
    - ``level``: "type" or "asset"; left out, a mapping with keys other
      than ``defaults`` and ``datapoints`` is a type, anything else an
      asset's list.
    - ``defaults``: a separate defaults block (as ``set_asset_datapoints``
      takes it).
    - ``known_ids``: datapoint ids that exist already: kept in any shape,
      never generated again (in any case), and on an asset they may leave
      the name out. Without them every id is a new one.
    - ``validate_datapoint``: the app's hook, called per row as the tools
      call it (the context of :func:`datapoint_context`, with ``merged`` the
      row itself: nothing is stored to merge it over). Synchronous hooks
      only; use :func:`parse_datapoint_document_async` for an async one.
    - ``connection``, ``asset``, ``asset_type_id``: what the context says
      on an asset (the driver comes from ``connection``), and the type's id
      on a type (default: the document's ``id``).

    Returns a :class:`DatapointDocument`. Never raises for a bad document.
    """
    doc, items = _prepare(document, level, defaults, known_ids, connection, asset,
                          asset_type_id)
    out, problems, warnings = check_rows(validate_datapoint, items, doc.kind)
    return _complete(doc, items, out, problems, warnings)


async def parse_datapoint_document_async(document, level=None, *, defaults=None,
                                         known_ids=(), validate_datapoint=None,
                                         connection=None, asset=None, asset_type_id=None):
    """:func:`parse_datapoint_document` for an app whose hook is async (a
    synchronous hook works here too)."""
    doc, items = _prepare(document, level, defaults, known_ids, connection, asset,
                          asset_type_id)
    out, problems, warnings = await check_rows_async(validate_datapoint, items, doc.kind)
    return _complete(doc, items, out, problems, warnings)
