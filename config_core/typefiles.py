"""Types as files (3.3, decision D13): the format of an exported or imported
asset type, without a store.

One file holds one type::

    type:                    # exactly what get_type gives: id, name, description,
      id: 6f1c...            # defaults, datapoints with their ids (a copy of a
      name: Carton packer    # preset also: preset, preset_version = where it
      datapoints: [...]      # was copied from)
    preset: Acme press       # optional, with preset_version: ship it as a preset
    preset_version: "2.1"
    content_sha256:          # optional: {version: hash of the type document}
      "2.1": 9f2c...

This is the format of the preset files an app bundles; an export is the same
file without the two preset keys (and without the hash ledger, which only an
app's own bundled files keep). Nothing here reads or writes a table.
"""

import hashlib
import json
import re

from . import model_rows as mr

# The keys of a file, and of the type document inside it.
FILE_KEYS = ("type", "preset", "preset_version", "content_sha256")
PRESET_KEYS = ("preset", "preset_version")
# A type file is at most this many bytes of UTF-8 text (a type holds at
# most 1000 datapoints; one datapoint is a few hundred bytes).
MAX_FILE_BYTES = 512 * 1024
PRESET_NAME_MAX = 100
_HASH = re.compile(r"^[0-9a-f]{64}$")


def content_hash(document):
    """The SHA-256 of a type document over its canonical JSON (keys sorted),
    so the hash follows the content and not the file's layout. The preset
    keys are not part of it (a preset's name and version are the file's own
    keys, not the type's content)."""
    body = {k: v for k, v in document.items() if k not in PRESET_KEYS}
    text = json.dumps(body, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _no_aliases(text):
    """A problem when the YAML text uses anchors and aliases (an alias
    bomb stays small as text and grows huge when read), else None."""
    try:
        import yaml
    except ImportError:
        return None
    try:
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, yaml.AliasEvent):
                return ("the file uses a YAML alias (*name); a type file is plain data - "
                        "write the repeated part out")
    except yaml.YAMLError:
        return None      # the real parse reports it, with its line
    return None


def _text_problem(value, what, limit):
    if not isinstance(value, str) or not value.strip() or "\n" in value or len(value) > limit:
        return f"{what} must be one line of text, at most {limit} characters"
    return None


def parse_type_file(value, max_bytes=None):
    """``(file, problems)``: a type file as text (YAML or JSON) or an
    already parsed mapping.

    ``file`` (None when there are problems) holds ``document`` (the type's
    document without the preset keys), ``asset_type_id``, ``name``,
    ``preset`` and ``preset_version`` (None for a plain file; both set for a
    preset file), ``origin`` ((preset, version) the type was copied from, or
    None), ``content_sha256`` (the hash of ``document``) and ``warnings``.
    The datapoints themselves are not judged here: the tools' own rules
    (put_type, write_preset_type) are."""
    limit = MAX_FILE_BYTES if max_bytes is None else max_bytes
    if isinstance(value, str):
        if len(value.encode("utf-8")) > limit:
            return None, [f"the file is larger than {limit // 1024} KiB - a type file "
                          "holds one type"]
        alias = _no_aliases(value)
        if alias:
            return None, [alias]
        parsed, problem = mr.parse_document(value)
        if problem:
            return None, [problem]
    elif isinstance(value, dict):
        parsed = value
    else:
        return None, ["the file must be YAML text of one type file"]
    if not isinstance(parsed, dict):
        return None, ["this is not a type file: its top level must be a mapping with a "
                      "`type:` key (export_type gives one)"]
    parsed = {str(k): v for k, v in parsed.items()}
    unknown = sorted(k for k in parsed if k not in FILE_KEYS)
    if unknown:
        hint = ""
        if "datapoints" in unknown or "name" in unknown:
            hint = (" - this looks like a bare type document (the YAML of get_type); in a "
                    "type file it sits under `type:`, which export_type writes")
        return None, [f"unknown key(s) in the file: {', '.join(unknown)}; a type file has "
                      f"{', '.join(FILE_KEYS)}" + hint]
    document = parsed.get("type")
    if not isinstance(document, dict):
        return None, ["this is not a type file: `type:` must hold the type document (a "
                      "mapping with id, name and datapoints)"]
    document = {str(k): v for k, v in document.items()}
    problems = []
    if not isinstance(document.get("datapoints"), list):
        problems.append("type.datapoints must be a list (`[]` for a type without datapoints)")
    ident = document.get("id")
    if ident in (None, ""):
        ident = document.get("asset_type_id")
    elif document.get("asset_type_id") not in (None, "") and \
            str(document["asset_type_id"]) != str(ident):
        problems.append("type.id and type.asset_type_id disagree")
    if not isinstance(ident, str) or not ident.strip():
        problems.append("the type needs its id (type.id): a file carries the ids, so that "
                        "importing it again updates the same type")
    name = document.get("name")
    if not isinstance(name, str) or not name.strip():
        problems.append("the type needs a name (type.name)")

    warnings = []
    preset, version = parsed.get("preset"), parsed.get("preset_version")
    if (preset is None) != (version is None):
        problems.append("preset and preset_version belong together: give both to ship the "
                        "type as a preset, neither for a plain type")
    if preset is not None and version is not None:
        problem = _text_problem(preset, "preset", PRESET_NAME_MAX)
        if problem:
            problems.append(problem)
        if isinstance(version, bool) or isinstance(version, float):
            problems.append(f"preset_version {version!r} was read as a number (1.10 would "
                            "become 1.1): write it in quotes, \"1.10\"")
            version = None
        elif isinstance(version, int):
            version = str(version)
        problem = _text_problem(version, "preset_version", 50) if version is not None else None
        if problem:
            problems.append(problem)
    # Where a copy of a preset came from (what get_type shows on it).
    origin = None
    origin_given = [document.get(k) for k in PRESET_KEYS]
    if any(not mr.empty(v) for v in origin_given):
        if preset is not None:
            warnings.append("type.preset and type.preset_version (where a copy came from) "
                            "were dropped: a preset type is not a copy of another")
        elif any(mr.empty(v) for v in origin_given):
            problems.append("type.preset and type.preset_version say where a copy came from: "
                            "give both or neither")
        else:
            origin = tuple(str(v).strip() for v in origin_given)
    for key in PRESET_KEYS:
        document.pop(key, None)
    ledger = parsed.get("content_sha256")
    if ledger is not None and not isinstance(ledger, dict):
        problems.append("content_sha256 must map a version to the hash of its type document")
        ledger = None
    if problems:
        return None, problems
    digest = content_hash(document)
    ledger = {str(k): str(v).strip().lower() for k, v in (ledger or {}).items()}
    for key, hexdigest in ledger.items():
        if not _HASH.match(hexdigest):
            return None, [f"content_sha256 {key!r} is not a SHA-256 (64 hex digits)"]
    if preset is None and ledger:
        warnings.append("content_sha256 is read only in a preset file; it was ignored")
    if preset is not None and str(version).strip() in ledger \
            and ledger[str(version).strip()] != digest:
        return None, [f"the file's content_sha256 for version {str(version).strip()!r} does "
                      "not match its type document: the type was edited without a new "
                      "preset_version (raise the version, and add its hash or drop the old "
                      "one)"]
    return {
        "document": document, "asset_type_id": ident.strip(), "name": name.strip(),
        "preset": preset.strip() if preset is not None else None,
        "preset_version": str(version).strip() if version is not None else None,
        "origin": origin, "content_sha256": digest, "warnings": warnings,
    }, []


def file_name_for(name):
    """A safe file name for a type: ``carton-packer-p200.type.yml``."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower().encode(
        "ascii", "ignore").decode()).strip("-")[:60]
    return f"{slug or 'type'}.type.yml"
