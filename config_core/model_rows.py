"""Pure helpers of the asset-model tools: datapoint ids, datapoint entries,
type documents (YAML), address parameters and value comparison.

Nothing here reads or writes a table. The rules mirror collector_core 4.0
(``collector_core.resolver``) where the gateway has one: the datapoint
columns, the merge of a later row over an earlier one, and the ``{name}``
placeholder grammar. They are copied, not imported -- this library imports
nothing -- and a change there is a coordinated release here.

A datapoint ENTRY is what a caller writes for one datapoint, in a type
document or in an asset's datapoint list::

    {id: glue_temp, name: Glue temperature, address: "DB{db}.DBD4",
     data_type: REAL, unit: degC, word_order: little}

The core's keys (``CORE_KEYS``) go into their columns; every other key is a
key of the protocol and goes into the JSON column ``protocol`` (decision D3).
A nested ``protocol:`` mapping is accepted too, and is how a protocol key
whose name collides with a core key is written.
"""

import difflib
import json
import re
import unicodedata
import uuid

from .handlers import _coerce_bool, _coerce_number

# --------------------------------------------------------------- columns

# The datapoint columns the core defines, the same on asset_type_datapoints,
# asset_datapoints and resolved_datapoints (collector_core.DATAPOINT_COLUMNS).
DATAPOINT_COLUMNS = (
    "name",
    "unit",
    "data_type",
    "scale",
    "semantic",
    "values",
    "description",
    "demo_value",
    "demo_variance",
    "address",
    "protocol",
)
JSON_COLUMNS = ("values", "protocol")
NUMBER_COLUMNS = ("scale", "demo_variance")
TEXT_COLUMNS = ("name", "unit", "data_type", "semantic", "description", "address")
# What only an asset's own row says about a datapoint.
ASSET_ONLY_COLUMNS = ("change_detection",)
# The keys of an entry that map onto a core column (everything but protocol).
CORE_KEYS = tuple(c for c in DATAPOINT_COLUMNS if c != "protocol")
# Keys an entry may carry besides the core keys and protocol keys.
_ID_KEYS = ("id", "datapoint_id")
_RESERVED_KEYS = frozenset(CORE_KEYS) | {
    "id", "datapoint_id", "protocol", "change_detection", "deleted",
}

# A NEW datapoint id: short, readable, lower case. Ids that exist already
# (a migrated datapoint keeps its old tag name) are accepted as they are.
DATAPOINT_ID_PATTERN = r"^[a-z0-9_]{1,64}$"
_DATAPOINT_ID_RE = re.compile(DATAPOINT_ID_PATTERN)
# A new id a caller GIVES (an ``id:`` in a document or an entry) may also
# carry upper-case letters (since 3.1), so a type can take over the old tag
# names of migrated machines (SET_ACT_POSITION, rChamberTemp1) under which
# their readings are stored. An id made from a name is always lower case
# (DATAPOINT_ID_PATTERN). Ids are compared without regard to case.
EXPLICIT_DATAPOINT_ID_PATTERN = r"^[A-Za-z0-9_]{1,64}$"
_EXPLICIT_DATAPOINT_ID_RE = re.compile(EXPLICIT_DATAPOINT_ID_PATTERN)
_ID_BASE_MAX = 48

# Type labels: free text, one line.
TYPE_NAME_MAX = 100

# --------------------------------------------------------------- ids


def new_id():
    """A generated entity id (connections, asset types, assets)."""
    return str(uuid.uuid4())


def canonical_uuid(value):
    """(canonical_text, problem). Ids a caller supplies for a connection,
    a type or an asset must be UUIDs (decision D5); any spelling uuid.UUID
    accepts, returned in its canonical lower-case form."""
    if not isinstance(value, str) or not value.strip():
        return None, "must be a non-empty UUID string"
    try:
        return str(uuid.UUID(value.strip())), None
    except ValueError:
        return None, f"{value!r} is not a UUID"


def is_new_datapoint_id(value):
    """Whether ``value`` has the shape of an id made from a name."""
    return isinstance(value, str) and bool(_DATAPOINT_ID_RE.fullmatch(value))


def is_explicit_datapoint_id(value):
    """Whether ``value`` may be given as a new datapoint id (3.1: letters of
    either case, digits and underscores, at most 64)."""
    return isinstance(value, str) and bool(_EXPLICIT_DATAPOINT_ID_RE.fullmatch(value))


_TRANSLITERATE = {"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe",
                  "Ü": "Ue", "ß": "ss"}


def datapoint_id_from_name(name, taken=()):
    """The readable id of a new datapoint, made from its name.

    The rule: German umlauts and ß are spelled out (ä -> ae), other accents
    dropped (é -> e); a word boundary inside camelCase becomes an underscore
    (GlueTemp -> glue_temp); the text is lower-cased and every run of
    characters other than a-z and 0-9 becomes one underscore, without
    leading or trailing ones; it is cut to 48 characters. An empty result is
    ``datapoint``. When the id is taken, ``_2``, ``_3``, ... is appended.
    ``Glue temperature`` -> ``glue_temperature``.

    ``taken`` is compared without regard to case: a migrated datapoint keeps
    its old tag name as id (``PV_B1``), and a new ``pv_b1`` next to it would
    be a different datapoint that reads like the same one.
    """
    text = "".join(_TRANSLITERATE.get(ch, ch) for ch in str(name or ""))
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text)
    text = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", text)
    text = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    text = text[:_ID_BASE_MAX].strip("_") or "datapoint"
    taken = {str(t).casefold() for t in taken}
    candidate, number = text, 2
    while candidate in taken:
        candidate = f"{text}_{number}"
        number += 1
    return candidate


# --------------------------------------------------------------- values


def empty(value):
    """Whether a column says nothing: null, absent, blank text or an empty
    JSON object (the resolver's reading, plus ``{}``)."""
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    if isinstance(value, dict) and not value:
        return True
    return False


# --------------------------------------------------------------- presets

# The writers whose rows are a user's: a type row with ``preset`` set that
# one of them wrote is a user's copy of a preset (copy_type); any other
# writer ("preset", the default of write_preset_type) marks the preset's own,
# read-only row.
USER_WRITERS = ("agent", "board")


def is_preset_row(row):
    """Whether a type row is a preset's own, shipped and read-only row:
    ``preset`` set and written by the preset loader, not by a user. A row
    with ``preset`` set that a user wrote (``configured_by`` agent or
    board) is a copy that records the preset it was made from."""
    if row is None or empty(row.get("preset")):
        return False
    return row.get("configured_by") not in USER_WRITERS


def is_preset_copy(row):
    """Whether a type row is a user's copy of a preset type."""
    return row is not None and not empty(row.get("preset")) and not is_preset_row(row)


def _version_parts(version):
    text = str(version if version is not None else "").strip().lower()
    if text[:1] == "v" and text[1:2].isdigit():
        text = text[1:]
    return [(1, int(p), "") if p.isdigit() else (0, 0, p)
            for p in re.findall(r"\d+|[a-z]+", text)]


def compare_versions(a, b):
    """-1, 0 or 1: preset version ``a`` older than, the same as or newer
    than ``b``. Compared part by part (``1.10`` > ``1.9``): numbers as
    numbers, other text as text, a leading ``v`` ignored; a missing part
    counts as 0 (``1`` == ``1.0``), and text after a number is a
    pre-release (``1.0rc1`` < ``1.0``)."""
    pa, pb = _version_parts(a), _version_parts(b)
    filler = (1, 0, "")
    for x, y in zip(pa + [filler] * (len(pb) - len(pa)),
                    pb + [filler] * (len(pa) - len(pb))):
        if x != y:
            return -1 if x < y else 1
    return 0


def json_object(value):
    """A JSON column as a dict (object or JSON text), None otherwise."""
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        if isinstance(parsed, dict):
            return {str(k): v for k, v in parsed.items()}
    return None


def _number_from(value):
    """A numeric column as a number (the platform returns numbers as text);
    whole numbers as int so YAML reads naturally. Unparsable stays as is."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        try:
            number = float(str(value).strip())
        except ValueError:
            return value
    if number.is_integer() and abs(number) < 2 ** 53:
        return int(number)
    return number


def demo_value_from(value):
    """demo_value is a text column holding a number or a boolean: read
    "true"/"false" as booleans and numeric text as numbers."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return _number_from(value)
    text = str(value).strip()
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    number = _number_from(text)
    return number if not isinstance(number, str) else text


def _compare_form(column, value):
    """The form two values of ``column`` are compared in."""
    if empty(value):
        return None
    if column == "address_params":
        parsed, problems = parse_address_params(value)
        return _plain(parsed if parsed is not None and not problems else value) or None
    if column in JSON_COLUMNS:
        parsed = json_object(value)
        return _plain(parsed if parsed is not None else value)
    if column in NUMBER_COLUMNS:
        number = _number_from(value)
        return float(number) if isinstance(number, (int, float)) and not isinstance(number, bool) else number
    if column == "demo_value":
        parsed = demo_value_from(value)
        if isinstance(parsed, (int, float)) and not isinstance(parsed, bool):
            return float(parsed)
        return parsed
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except ValueError:
        return str(value)


def _plain(value):
    """JSON content with numbers compared by value."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return float(value)
    return value


def same_value(column, a, b):
    """Whether two values of a column say the same: empty equals empty,
    numbers by value (also as text), JSON by content, demo_value as the
    number or boolean it holds."""
    return _compare_form(column, a) == _compare_form(column, b)


def row_diff(desired, existing, columns):
    """{column: {"from", "to"}} for the columns whose values differ."""
    existing = existing or {}
    return {
        column: {"from": existing.get(column), "to": desired.get(column)}
        for column in columns
        if not same_value(column, desired.get(column), existing.get(column))
    }


# --------------------------------------------------------------- entries


def _text(value, key):
    """A text column from an entry: text, or a number written as text."""
    if value is None or isinstance(value, str):
        return value, None
    if isinstance(value, bool):
        return None, f"{key}: {value!r} is not text"
    if isinstance(value, (int, float)):
        return str(_number_from(value)), None
    return None, f"{key}: must be text, got {type(value).__name__}"


def _values_map(value):
    """(mapping_or_None, problem) for the ``values`` column: value -> text."""
    if value is None:
        return None, None
    parsed = value if isinstance(value, dict) else json_object(value)
    if parsed is None:
        return None, "values: must be a mapping from value to its meaning"
    result = {}
    for key, text in parsed.items():
        if isinstance(key, bool):
            key = "true" if key else "false"
        elif isinstance(key, float) and key.is_integer():
            key = str(int(key))
        if isinstance(text, (dict, list)):
            return None, f"values: the meaning of {key!r} must be text"
        result[str(key)] = text if isinstance(text, str) else (
            "" if text is None else str(text))
    return result, None


def _demo_value(value):
    if value is None or isinstance(value, (bool, int, float)):
        return value, None
    if isinstance(value, str):
        return value, None
    return None, "demo_value: must be a number, a boolean or text"


def _json_safe(value, where):
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return f"{where}: is not JSON"
    return None


def _core_value(key, value):
    """(coerced, problem) for one core key of an entry."""
    if key in NUMBER_COLUMNS:
        number, problem = _coerce_number(value)
        return number, (f"{key}: {problem}" if problem else None)
    if key == "values":
        return _values_map(value)
    if key == "demo_value":
        return _demo_value(value)
    return _text(value, key)


def parse_entry(entry, *, level, defaults=None):
    """Parse one datapoint entry.

    Returns ``(parsed, problems)`` where ``parsed`` is
    ``{"id": str|None, "deleted": bool, "columns": {...}}`` and ``columns``
    holds ONLY the columns the entry (with ``defaults`` filled in) sets:
    core columns, ``protocol`` (a dict, merged from the flat protocol keys
    and a nested ``protocol`` mapping) and, on an asset, ``change_detection``.
    An explicit null is kept (it clears the column on a partial write).

    ``level`` is "type" or "asset". ``defaults`` is a parsed defaults block
    (see :func:`parse_defaults`): its keys are written into the entry when
    the entry does not set them.
    """
    if not isinstance(entry, dict):
        return None, [f"every datapoint must be a mapping, got {type(entry).__name__}"]
    problems = []
    entry = {str(k): v for k, v in entry.items()}
    datapoint_id = None
    given = [entry[k] for k in _ID_KEYS if entry.get(k) is not None]
    if any(isinstance(v, (dict, list, bool)) for v in given):
        problems.append("id must be text")
    elif given:
        ids = {str(v).strip() for v in given}
        if len(ids) > 1:
            problems.append("id and datapoint_id disagree")
        datapoint_id = sorted(ids)[0] or None
    deleted = False
    if "deleted" in entry:
        flag, problem = _coerce_bool(entry["deleted"])
        if problem or level != "asset":
            problems.append(
                "deleted is not a key of a type datapoint - leave the datapoint "
                "out of the document to remove it" if level != "asset"
                else f"deleted: {problem}"
            )
        else:
            deleted = flag

    columns, protocol, protocol_given = {}, {}, False
    for key, value in entry.items():
        if key in _ID_KEYS or key == "deleted":
            continue
        if key in CORE_KEYS:
            coerced, problem = _core_value(key, value)
            if problem:
                problems.append(problem)
            else:
                columns[key] = coerced
        elif key == "change_detection":
            if level != "asset":
                problems.append(
                    "change_detection is set per asset, not on a type datapoint"
                )
                continue
            if value is None:
                columns[key] = None
            else:
                flag, problem = _coerce_bool(value)
                if problem:
                    problems.append(f"change_detection: {problem}")
                else:
                    columns[key] = flag
        elif key == "protocol":
            protocol_given = True
            if value is None:
                continue
            nested = value if isinstance(value, dict) else json_object(value)
            if nested is None:
                problems.append("protocol: must be a mapping of protocol keys")
                continue
            for pkey, pvalue in nested.items():
                pkey = str(pkey)
                if pkey in protocol and protocol[pkey] != pvalue:
                    problems.append(f"protocol key {pkey} is given twice with different values")
                protocol[pkey] = pvalue
        else:
            if key in protocol and protocol[key] != value:
                problems.append(f"protocol key {key} is given twice with different values")
            protocol[key] = value
            protocol_given = True
    for pkey, pvalue in protocol.items():
        problem = _json_safe(pvalue, f"protocol key {pkey}")
        if problem:
            problems.append(problem)

    for key, value in (defaults or {}).items():
        if key == "protocol":
            for pkey, pvalue in value.items():
                if pkey not in protocol:
                    protocol[pkey] = pvalue
                    protocol_given = True
        elif key not in columns:
            if key == "change_detection" and level != "asset":
                continue
            columns[key] = value
    if protocol_given:
        # A protocol key set to null stays in the dict here: on a partial
        # write it removes that key from the stored object; rows are built
        # with clean_protocol, which leaves it out.
        columns["protocol"] = protocol or None
    return {"id": datapoint_id, "deleted": deleted, "columns": columns}, problems


def parse_defaults(block, *, level):
    """(defaults, problems) for a ``defaults:`` block: the core keys and
    protocol keys every datapoint gets unless it sets them itself, in the
    form :func:`parse_entry` merges (core columns, plus ``protocol`` as a
    dict). An id or a name cannot be a default."""
    if block is None:
        return {}, []
    if not isinstance(block, dict):
        return None, ["defaults: must be a mapping"]
    bad = sorted(k for k in block if str(k) in ("id", "datapoint_id", "name", "deleted"))
    if bad:
        return None, [f"defaults: {', '.join(bad)} cannot be a default"]
    parsed, problems = parse_entry(dict(block), level=level)
    if problems:
        return None, [f"defaults: {p}" for p in problems]
    defaults = dict(parsed["columns"])
    if defaults.get("protocol") is None:
        defaults.pop("protocol", None)
    return defaults, []


def suspicious_protocol_keys(columns):
    """Protocol keys that look like a misspelt core key (``units``,
    ``datatype``), for a warning: they are stored as protocol keys."""
    warnings = []
    for key in (columns.get("protocol") or {}):
        close = difflib.get_close_matches(key, CORE_KEYS + ("change_detection",), n=1, cutoff=0.8)
        if close:
            warnings.append(
                f"{key!r} is stored as a protocol key - did you mean {close[0]!r}?"
            )
    return warnings


def clean_protocol(protocol):
    """A protocol object without its null keys; None when nothing is left."""
    if not isinstance(protocol, dict):
        return protocol
    return {k: v for k, v in protocol.items() if v is not None} or None


def full_row(columns, level):
    """Every datapoint column of the level, None where the entry sets none:
    the row a full (replacing) write sends, so nothing stale carries over."""
    row = {name: columns.get(name) for name in row_columns(level)}
    row["protocol"] = clean_protocol(row["protocol"])
    return row


def row_columns(level):
    return DATAPOINT_COLUMNS + (ASSET_ONLY_COLUMNS if level == "asset" else ())


def row_to_entry(row, level):
    """A stored datapoint row as an entry: ``id`` first, the core columns
    that are set, the protocol keys flat (nested under ``protocol`` only
    when a key collides with a reserved key)."""
    entry = {"id": row.get("datapoint_id")}
    for column in CORE_KEYS:
        value = row.get(column)
        if empty(value):
            continue
        if column in NUMBER_COLUMNS:
            value = _number_from(value)
        elif column == "demo_value":
            value = demo_value_from(value)
        elif column == "values":
            value = json_object(value) or value
        entry[column] = value
    if level == "asset" and row.get("change_detection") is not None:
        entry["change_detection"] = bool(row.get("change_detection"))
    protocol = json_object(row.get("protocol")) or {}
    nested = {}
    for key in sorted(protocol):
        if protocol[key] is None:
            continue
        if key in _RESERVED_KEYS:
            nested[key] = protocol[key]
        else:
            entry[key] = protocol[key]
    if nested:
        entry["protocol"] = nested
    return entry


# --------------------------------------------------------------- merging


def merge_datapoint(earlier, later):
    """``later`` over ``earlier`` the way collector_core's resolver merges:
    an empty later column keeps the earlier value; values and protocol merge
    key by key."""
    merged = {column: (earlier or {}).get(column) for column in DATAPOINT_COLUMNS}
    for column in DATAPOINT_COLUMNS:
        value = (later or {}).get(column)
        if empty(value):
            continue
        if column in JSON_COLUMNS:
            new = json_object(value)
            if new is not None:
                old = json_object(merged[column])
                value = {**old, **new} if old is not None else new
        merged[column] = value
    return merged


# --------------------------------------------------------------- params

# collector_core.resolver's grammar: {name} with [a-z0-9_]+; {{ and }} are
# literal braces; a single brace or another name is an error.
_TOKEN = re.compile(r"\{\{|\}\}|\{([^{}]*)\}|[{}]")
_PARAM_NAME = re.compile(r"[a-z0-9_]+")


def placeholders(text):
    """(names, problems) of one address or protocol text."""
    names, problems = [], []
    if not isinstance(text, str):
        return names, problems
    for match in _TOKEN.finditer(text):
        token = match.group(0)
        if token in ("{{", "}}"):
            continue
        name = match.group(1)
        if name is None:
            problems.append(
                f"has a single '{token}'; write {token}{token} for a literal brace"
            )
        elif not _PARAM_NAME.fullmatch(name):
            problems.append(
                f"has the placeholder '{token}', and '{name}' is not a valid address "
                "parameter name (lower-case letters, digits and underscores)"
            )
        else:
            names.append(name)
    return names, problems


def datapoint_placeholders(datapoint_id, row):
    """(names_needed, problems) of one merged datapoint row: placeholders
    in ``address`` and in the top-level text values of ``protocol``, the
    only places the gateway fills them."""
    needed, problems = [], []
    address = row.get("address")
    names, found = placeholders(address)
    needed += names
    problems += [f"datapoint {datapoint_id}: the address {address!r} {p}" for p in found]
    protocol = json_object(row.get("protocol")) or {}
    for key, value in protocol.items():
        names, found = placeholders(value)
        needed += names
        problems += [
            f"datapoint {datapoint_id}: the protocol key {key} {value!r} {p}"
            for p in found
        ]
    return needed, problems


def check_address_params(merged_rows, params):
    """Problems of an asset's list against its ``address_params``: a
    placeholder without a value, or a malformed one. ``merged_rows`` is
    ``{datapoint_id: merged row}`` (type rows with the asset's own rows over
    them), ``params`` the parsed address_params."""
    problems, missing = [], {}
    for datapoint_id in sorted(merged_rows):
        names, found = datapoint_placeholders(datapoint_id, merged_rows[datapoint_id])
        problems += found
        for name in names:
            if params.get(name) is None:
                missing.setdefault(name, []).append(datapoint_id)
    for name in sorted(missing):
        ids = missing[name]
        shown = ", ".join(ids[:5]) + (f" and {len(ids) - 5} more" if len(ids) > 5 else "")
        problems.append(
            f"the address parameter '{name}' is needed by datapoint(s) {shown} "
            "but the asset does not set it in address_params"
        )
    return problems


def address_param_issues(merged_rows, params):
    """{datapoint_id: set of issues} of an asset's list against its
    ``address_params``: ``("missing", name)`` for a placeholder without a
    value, ``("malformed", text)`` for a malformed placeholder. The same
    findings as :func:`check_address_params`, per datapoint, so a change can
    be judged by what it adds."""
    issues = {}
    for datapoint_id, row in merged_rows.items():
        names, found = datapoint_placeholders(datapoint_id, row)
        found_issues = {("malformed", text) for text in found}
        found_issues |= {("missing", name) for name in names if params.get(name) is None}
        if found_issues:
            issues[datapoint_id] = found_issues
    return issues


def fill_placeholders(text, params):
    """(filled_text, problem): ``text`` with every ``{name}`` replaced by
    ``params[name]`` and ``{{``/``}}`` turned into single braces, the rule of
    collector_core's ``resolver.fill_placeholders`` (a whole number renders
    without a decimal point). A placeholder without a value, an invalid name
    or a single brace is a problem, and the text stays unfilled."""
    problems = []

    def replace(match):
        token = match.group(0)
        if token == "{{":
            return "{"
        if token == "}}":
            return "}"
        name = match.group(1)
        if name is None:
            problems.append(f"has a single '{token}'; write {token}{token} for a literal brace")
        elif not _PARAM_NAME.fullmatch(name):
            problems.append(
                f"has the placeholder '{token}', and '{name}' is not a valid address "
                "parameter name (lower-case letters, digits and underscores)")
        else:
            value = params.get(name)
            if value is None:
                problems.append(
                    f"needs the address parameter '{name}', which the asset does not set")
            elif isinstance(value, bool) or not isinstance(value, (str, int, float)):
                problems.append(f"the address parameter '{name}' is not a text or a number")
            elif isinstance(value, float) and value.is_integer():
                return str(int(value))
            else:
                return str(value)
        return token

    filled = _TOKEN.sub(replace, text)
    return (text, problems[0]) if problems else (filled, None)


def fill_address_params(datapoint_id, row, params):
    """(filled_row, problem): ``row`` (merged datapoint columns) with the
    placeholders in ``address`` and in the top-level text values of
    ``protocol`` filled from ``params``, as the gateway's resolver fills
    them; ``(None, problem)`` when one cannot be filled -- the gateway then
    keeps the asset's last list (``asset_status.resolve_detail``)."""
    filled = dict(row)
    if isinstance(filled.get("address"), str):
        text, problem = fill_placeholders(filled["address"], params)
        if problem:
            return None, f"Datapoint {datapoint_id}: the address '{filled['address']}' {problem}."
        filled["address"] = text
    protocol = json_object(filled.get("protocol"))
    if protocol is not None:
        result = {}
        for key, value in protocol.items():
            if isinstance(value, str):
                text, problem = fill_placeholders(value, params)
                if problem:
                    return None, (f"Datapoint {datapoint_id}: the protocol key {key} "
                                  f"'{value}' {problem}.")
                value = text
            result[key] = value
        filled["protocol"] = result
    return filled, None


# The text form of address parameters, as users type them on the board:
# "name=value" pairs separated by commas, semicolons or line breaks. The rule
# mirrors collector_core.resolver.parse_address_params (copied, not imported).
_PARAM_SEPARATORS = ",;\r\n"
# A number in the text form; a value with a leading zero (007) stays text.
_PARAM_NUMBER = re.compile(r"[+-]?(0|[1-9][0-9]*)(\.[0-9]+)?")
ADDRESS_PARAMS_EXAMPLE = "db=11, unit=3"


def _param_value(text):
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    if _PARAM_NUMBER.fullmatch(text):
        return float(text) if "." in text else int(text)
    return text


def _split_param_pairs(text):
    """(pairs, problem): the pairs of the text form; a value that starts with
    a quote runs to the closing quote, separators included."""
    pairs, current, quote, in_value = [], "", None, False
    for char in text:
        if quote:
            current += char
            if char == quote:
                quote = None
            continue
        if char in _PARAM_SEPARATORS:
            pairs.append(current)
            current, in_value = "", False
            continue
        if in_value and char in "\"'" and not current.split("=", 1)[1].strip():
            quote = char
        if char == "=":
            in_value = True
        current += char
    if quote:
        return [], f"address_params: a quote in '{current.strip()}' is not closed"
    pairs.append(current)
    return [pair.strip() for pair in pairs if pair.strip()], None


def _params_from_text(text):
    """(params_or_None, problems) of the text form ``db=11, unit=3``."""
    pairs, problem = _split_param_pairs(text)
    if problem:
        return None, [problem]
    parsed = {}
    for pair in pairs:
        name, equals, value = pair.partition("=")
        name, value = name.strip().lower(), value.strip()
        if not equals or not name:
            return None, [f"address_params: '{pair}' is not a name=value pair; write them as "
                          f"{ADDRESS_PARAMS_EXAMPLE}"]
        if not value:
            return None, [f"address_params: {name} has no value"]
        if name in parsed:
            return None, [f"address_params: {name} is given twice"]
        parsed[name] = _param_value(value)
    return parsed, []


def parse_address_params(value):
    """(params_or_None, problems): an asset's address parameters from either
    way they are written -- the text users type (``db=11, unit=3``: pairs
    separated by commas, semicolons or line breaks, a quoted value taken as
    it is, a number without a leading zero a number, names in lower case)
    or a JSON object (``{"db": 11}``, an object or its JSON text). Names are
    lower-case letters, digits and underscores; values text or numbers.
    Mirrors collector_core's ``parse_address_params``, so the tools read a
    row as the gateway does."""
    if value is None:
        return None, []
    if isinstance(value, dict):
        parsed = value
    elif isinstance(value, str) and not value.strip().startswith("{"):
        if not value.strip():
            return {}, []
        parsed, problems = _params_from_text(value)
        if parsed is None:
            return None, problems
    else:
        parsed = json_object(value)
    if parsed is None:
        return None, [f"address_params must be name=value pairs such as {ADDRESS_PARAMS_EXAMPLE} "
                      "(or an object of name: value)"]
    problems, result = [], {}
    for name, item in parsed.items():
        name = str(name)
        if not _PARAM_NAME.fullmatch(name):
            problems.append(
                f"address_params: {name!r} is not a valid parameter name "
                "(lower-case letters, digits and underscores)"
            )
            continue
        if isinstance(item, bool) or not isinstance(item, (str, int, float)):
            problems.append(f"address_params: {name} must be text or a number")
            continue
        result[name] = item
    return result, problems


def format_address_params(params):
    """Address parameters as users write them, ``db=11, unit=3``; a value
    that would not read back as it is gets quotes. Mirrors collector_core's
    ``format_address_params``."""
    parts = []
    for name, item in (params or {}).items():
        text = str(int(item)) if isinstance(item, float) and item.is_integer() else str(item)
        if isinstance(item, str) and (
                text != text.strip() or not text or _PARAM_NUMBER.fullmatch(text)
                or any(c in text for c in ",;\r\n\"'")):
            quote = "'" if '"' in text else '"'
            text = f"{quote}{text}{quote}"
        parts.append(f"{name}={text}")
    return ", ".join(parts)


# --------------------------------------------------------------- documents


def parse_document(value):
    """(document_or_None, problem): a type document given as YAML text, JSON
    text or an already parsed object. YAML needs PyYAML (the ``yaml`` extra);
    without it JSON text still works, since JSON is YAML."""
    if isinstance(value, (dict, list)):
        return value, None
    if not isinstance(value, str) or not value.strip():
        return None, "the document must be YAML text or an object"
    try:
        import yaml
    except ImportError:
        try:
            return json.loads(value), None
        except ValueError:
            return None, (
                "the document is not JSON, and YAML cannot be read here "
                "(PyYAML is not installed on this gateway)"
            )
    try:
        return yaml.safe_load(value), None
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        reason = getattr(e, "problem", None) or str(e)
        return None, f"the YAML could not be read{where}: {reason}"


def dump_document(document):
    """A document as YAML text (JSON text when PyYAML is not installed --
    JSON is YAML, so it reads back the same)."""
    try:
        import yaml
    except ImportError:
        return json.dumps(document, indent=2, ensure_ascii=False)
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True,
                          default_flow_style=False, width=100)


def factor_defaults(entries):
    """(defaults, entries): protocol keys that every entry sets to the same
    value move into a ``defaults`` block (at least two entries). Writing the
    result back gives the same rows, since a default is written into each
    entry that does not set the key."""
    if len(entries) < 2:
        return {}, entries
    common = None
    for entry in entries:
        keys = {
            k: v for k, v in entry.items()
            if k not in _RESERVED_KEYS and k != "id"
        }
        if common is None:
            common = dict(keys)
        else:
            common = {k: v for k, v in common.items() if k in keys and keys[k] == v}
        if not common:
            return {}, entries
    reduced = [
        {k: v for k, v in entry.items() if k not in common}
        for entry in entries
    ]
    return dict(sorted(common.items())), reduced
