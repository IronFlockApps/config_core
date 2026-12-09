"""3.3: types as files (decision D13). One file format for export and import;
a plain file is written under its ids (an overwrite only after a dry run that
showed what changes and which machines it reaches), a file with a preset name
and version becomes a read-only preset through write_preset_type. Two
separate fakes stand for two installations."""

import json

import pytest
import yaml

import config_core
from config_core import MODEL_TOPICS, parse_type_file, type_content_hash
from config_core import typefiles
from test_asset_model import PACKER, check, make, seed, writes
from test_inherited_validation import driver_hook

TYPE_TABLES = ("asset_types", "asset_type_datapoints")
BUNDLED = [{"preset": "PackML", "asset_type_id": "packml.unit"},
           {"preset": "EUROMAP 77", "asset_type_id": "euromap77.imm"}]

CATALOG = {
    "id": "acme.press",
    "name": "Acme press",
    "description": "Data catalog of the Acme press",
    "datapoints": [
        {"id": "state", "name": "State", "address": "DB1.DBW0", "data_type": "INT",
         "values": {"1": "idle", "2": "run"}},
        {"id": "count", "name": "Count", "address": "DB1.DBD2", "data_type": "DINT"},
        {"id": "speed", "name": "Speed", "address": "DB1.DBD6", "data_type": "REAL"},
    ],
}


def catalog_v2():
    document = yaml.safe_load(yaml.safe_dump(CATALOG))
    document["datapoints"] = [
        {"id": "state", "name": "State", "address": "DB1.DBW0", "data_type": "INT",
         "values": {"1": "idle", "2": "run", "3": "held"}},
        {"id": "count", "name": "Count", "address": "DB1.DBD2", "data_type": "DINT"},
        {"id": "mode", "name": "Mode", "address": "DB1.DBW10", "data_type": "INT"},
    ]
    return document


def preset_file(document=CATALOG, version="1", preset="Acme press data", **extra):
    return yaml.safe_dump({"preset": preset, "preset_version": version,
                           "type": document, **extra}, sort_keys=False)


def plain_file(document):
    return yaml.safe_dump({"type": document}, sort_keys=False)


def tidy(rows):
    """Rows as another installation would hold them: without who and when."""
    drop = {"tsp", "authid", "device_key", "configured_by", "latest_flag"}
    return sorted(({k: v for k, v in r.items() if k not in drop} for r in rows),
                  key=lambda r: json.dumps(r, sort_keys=True, default=str))


def latest_rows(fake, table, tid):
    latest = {}
    for row in fake.rows(table):
        if row.get("asset_type_id") == tid:
            latest[row.get("datapoint_id")] = row
    return [r for r in latest.values() if not r.get("deleted")]


async def install(h, text, **kw):
    return check(await h["import_type"](file=text, **kw))


async def install_all(h, text):
    """dry run, then the real call with the dry run's confirm when needed."""
    dry = await install(h, text, dry_run=True)
    assert dry["ok"], dry
    args = {"confirm": dry["confirm"]} if dry.get("needs_confirmation") else {}
    return dry, await install(h, text, **args)


def test_the_new_tools_have_default_topics_and_the_version_is_3_3_0():
    assert MODEL_TOPICS["export_type"] == "app_asset_types.export"
    assert MODEL_TOPICS["import_type"] == "app_asset_types.import"
    assert config_core.__version__ == "3.3.0"


# ---------------------------------------------------------------- the format


def test_a_plain_file_and_a_preset_file_parse_to_the_same_document():
    plain, problems = parse_type_file(plain_file(CATALOG))
    assert problems == [] and plain["preset"] is None and plain["origin"] is None
    assert plain["asset_type_id"] == "acme.press" and plain["name"] == "Acme press"
    shipped, problems = parse_type_file(preset_file())
    assert problems == [] and (shipped["preset"], shipped["preset_version"]) == (
        "Acme press data", "1")
    assert shipped["document"] == plain["document"]
    assert shipped["content_sha256"] == type_content_hash(CATALOG)


def test_the_hash_ledger_of_a_file_is_checked_against_its_version():
    digest = type_content_hash(CATALOG)
    ok, problems = parse_type_file(preset_file(content_sha256={"1": digest}))
    assert problems == []
    _, problems = parse_type_file(preset_file(content_sha256={"1": "0" * 64}))
    assert "edited without a new" in problems[0]
    # another version's hash is history; not judged
    _, problems = parse_type_file(preset_file(version="2", content_sha256={"1": "0" * 64}))
    assert problems == []
    _, problems = parse_type_file(preset_file(content_sha256={"1": "nothash"}))
    assert "SHA-256" in problems[0]
    plain, problems = parse_type_file(plain_file(CATALOG) + "content_sha256: {'1': '%s'}\n"
                                      % digest)
    assert problems == [] and "ignored" in plain["warnings"][0]


@pytest.mark.parametrize("text, expect", [
    ("- a\n- b\n", "not a type file"),
    ("just text", "not a type file"),
    ("", "YAML text"),
    ("type: [1, 2]\n", "must hold the type document"),
    ("{{{", "YAML"),
    ("name: x\ndatapoints: []\n", "bare type document"),
    ("type: {name: x, datapoints: []}\n", "needs its id"),
    ("type: {id: a, datapoints: []}\n", "needs a name"),
    ("type: {id: a, name: x}\n", "datapoints must be a list"),
    ("type: {id: a, name: x, datapoints: []}\nflavour: sweet\n", "unknown key"),
    ("preset: P\ntype: {id: a, name: x, datapoints: []}\n", "belong together"),
    ("preset_version: '1'\ntype: {id: a, name: x, datapoints: []}\n", "belong together"),
    ("preset: P\npreset_version: 1.10\ntype: {id: a, name: x, datapoints: []}\n",
     "write it in quotes"),
    ("type: {id: a, name: x, datapoints: [], preset: P}\n", "give both or neither"),
    ("type: {id: a, name: x, datapoints: [{name: &p y}, *p]}\n", "alias"),
    ("type: {id: a, name: x, datapoints: []}\n---\ntype: {id: b, name: y, datapoints: []}\n",
     "YAML"),
])
def test_files_that_are_not_type_files_are_named_as_such(text, expect):
    parsed, problems = parse_type_file(text)
    assert parsed is None and any(expect in p for p in problems), problems


def test_an_integer_version_is_text_and_a_file_over_the_limit_is_refused():
    parsed, problems = parse_type_file(
        "preset: P\npreset_version: 3\ntype: {id: a, name: x, datapoints: []}\n")
    assert problems == [] and parsed["preset_version"] == "3"
    parsed, problems = parse_type_file(plain_file(CATALOG), max_bytes=50)
    assert parsed is None and "larger" in problems[0]


# ---------------------------------------------------------------- export


async def test_an_export_carries_the_type_and_datapoint_ids_and_imports_elsewhere_the_same():
    a, _, _, ha = make()
    b, _, _, hb = make()
    check(await ha["put_type"](document=PACKER))
    tid = check(await ha["list_types"]())["asset_types"][0]["asset_type_id"]
    exported = check(await ha["export_type"](asset_type_id="Carton packer P200"))
    assert exported["kind"] == "type" and exported["asset_type_id"] == tid
    assert exported["file_name"] == "carton-packer-p200.type.yml"
    assert exported["datapoint_count"] == 3 and exported["bytes"] == len(
        exported["file"].encode())
    body = yaml.safe_load(exported["file"])
    assert list(body) == ["type"] and body["type"]["id"] == tid
    assert [d["id"] for d in body["type"]["datapoints"]] == [
        "carton_count", "glue_temperature", "state"]
    # into the other installation: a new type, no overwrite question
    dry = await install(hb, exported["file"], dry_run=True)
    assert dry["status"] == "dry_run" and dry["result"] == "would_write"
    assert dry["created"] is True and dry["needs_confirmation"] is False
    assert "confirm" not in dry and writes(b) == []
    done = await install(hb, exported["file"])
    assert done["status"] == "applied" and done["result"] == "written", done
    assert done["asset_type_id"] == tid and done["kind"] == "type"
    for table in TYPE_TABLES:
        assert tidy(latest_rows(a, table, tid)) == tidy(latest_rows(b, table, tid)), table
    assert b.latest("asset_types", asset_type_id=tid)["configured_by"] == "agent"
    # the same file again: nothing changes
    again = await install(hb, exported["file"])
    assert again["status"] == "no_change" and again["result"] == "unchanged"
    # and the second installation exports the same file
    assert check(await hb["export_type"](asset_type_id=tid))["file"] == exported["file"]


async def test_export_refuses_a_deleted_and_an_unknown_type_and_a_file_too_big_to_import(
        monkeypatch):
    _, _, _, h = make()
    tid = check(await h["put_type"](document=PACKER))["asset_type_id"]
    assert check(await h["export_type"](asset_type_id="nope"))["code"] == "not_found"
    monkeypatch.setattr(typefiles, "MAX_FILE_BYTES", 100)
    assert check(await h["export_type"](asset_type_id=tid))["code"] == "limit_exceeded"
    monkeypatch.undo()
    check(await h["delete_type"](asset_type_id=tid))
    assert check(await h["export_type"](asset_type_id=tid))["code"] == "not_found"


async def test_an_exported_copy_of_a_preset_records_where_it_came_from_and_never_imports_as_a_preset():
    a, _, _, ha = make()
    b, _, _, hb = make()
    check(await ha["import_type"](file=preset_file()))
    copy = check(await ha["copy_type"](asset_type_id="acme.press", name="Line copy"))
    exported = check(await ha["export_type"](asset_type_id=copy["asset_type_id"]))
    assert exported["kind"] == "copy" and exported["preset"] == "Acme press data"
    body = yaml.safe_load(exported["file"])
    assert "preset" not in body                       # the file is not a preset file
    assert (body["type"]["preset"], body["type"]["preset_version"]) == (
        "Acme press data", "1")
    done = await install(hb, exported["file"])
    assert done["result"] == "written" and done["kind"] == "type", done
    row = b.latest("asset_types", asset_type_id=copy["asset_type_id"])
    assert (row["preset"], row["preset_version"], row["configured_by"]) == (
        "Acme press data", "1", "agent")
    got = check(await hb["get_type"](asset_type_id=copy["asset_type_id"]))
    assert got["preset_type"] is False                # a type users change
    changed = yaml.safe_load(got["yaml"])
    changed["datapoints"].append({"name": "Extra", "address": "DB1.DBW30"})
    assert check(await hb["put_type"](document=changed))["status"] == "applied"
    # a file claiming another origin for the stored type keeps the stored record
    other = yaml.safe_load(exported["file"])
    other["type"]["preset_version"] = "9"
    other["type"]["description"] = "changed"
    dry = await install(hb, yaml.safe_dump(other), dry_run=True)
    assert any("record is kept" in w for w in dry["warnings"]), dry


async def test_the_export_of_a_presets_own_type_is_a_preset_file():
    a, _, _, ha = make()
    b, _, _, hb = make()
    check(await ha["import_type"](file=preset_file(version="1.2")))
    exported = check(await ha["export_type"](asset_type_id="acme.press"))
    assert exported["kind"] == "preset"
    body = yaml.safe_load(exported["file"])
    assert (body["preset"], body["preset_version"]) == ("Acme press data", "1.2")
    assert "preset" not in body["type"] and "preset_version" not in body["type"]
    done = await install(hb, exported["file"])
    assert done["result"] == "written" and done["kind"] == "preset"
    assert check(await hb["get_type"](asset_type_id="acme.press"))["preset_type"] is True


# ---------------------------------------------------------------- plain import


async def test_importing_a_plain_file_again_overwrites_only_after_a_dry_run_that_names_the_machine():
    fake, _, _, h = make(validate_datapoint=driver_hook())
    tid = check(await h["put_type"](document=PACKER))["asset_type_id"]
    plc = check(await h["create_connection"](fields={"name": "PLC", "driver": "s7",
                                                     "host": "10.0.0.1"}))["connection_id"]
    asset = check(await h["create_asset"](fields={
        "name": "Packer 1", "connection_id": plc, "asset_type_id": tid,
        "address_params": {"db": 1}}))["asset_id"]
    file = yaml.safe_load(check(await h["export_type"](asset_type_id=tid))["file"])
    file["type"]["description"] = "Edited by the builder"
    file["type"]["datapoints"].append({"id": "mode", "name": "Mode", "address": "DB{db}.DBW10",
                                       "data_type": "INT"})
    text = yaml.safe_dump(file, sort_keys=False)

    dry = await install(h, text, dry_run=True)
    assert dry["result"] == "would_write" and dry["needs_confirmation"] is True
    assert dry["type_changes"]["description"]["to"] == "Edited by the builder"
    assert dry["datapoints"]["added"] == ["mode"]
    (reach,) = dry["affected_assets"]
    assert reach["asset_id"] == asset and reach["name"] == "Packer 1"
    assert writes(fake, "asset_type_datapoints")[-1]["datapoint_id"] != "mode"

    before = len(fake.payloads)
    for args in ({}, {"confirm": "0123456789abcdef"}):
        refused = await install(h, text, **args)
        assert refused["code"] == "confirmation_required" and refused["result"] == "refused"
        assert refused["confirm"] == dry["confirm"] and refused["affected_count"] == 1
    assert len(fake.payloads) == before

    done = await install(h, text, confirm=dry["confirm"])
    assert done["result"] == "written" and done["asset_type_id"] == tid, done
    assert done["datapoints"]["added"] == ["mode"]
    assert len(latest_rows(fake, "asset_type_datapoints", tid)) == 4
    assert fake.latest("asset_types", asset_type_id=tid)["description"] == "Edited by the builder"
    # the same type, not a second one
    assert len(check(await h["list_types"]())["asset_types"]) == 1
    assert (await install(h, text))["result"] == "unchanged"


async def test_a_confirm_is_good_only_for_the_change_the_dry_run_showed():
    fake, _, _, h = make()
    tid = check(await h["put_type"](document=PACKER))["asset_type_id"]
    file = yaml.safe_load(check(await h["export_type"](asset_type_id=tid))["file"])
    file["type"]["description"] = "one"
    text = yaml.safe_dump(file, sort_keys=False)
    dry = await install(h, text, dry_run=True)
    # someone changes the type before the user agrees
    document = yaml.safe_load(check(await h["get_type"](asset_type_id=tid))["yaml"])
    document["datapoints"].append({"name": "Late", "address": "DB{db}.DBW40"})
    check(await h["put_type"](document=document))
    stale = await install(h, text, confirm=dry["confirm"])
    assert stale["code"] == "confirmation_required"
    assert stale["confirm"] != dry["confirm"]
    assert (await install(h, text, confirm=stale["confirm"]))["result"] == "written"


async def test_a_deleted_type_comes_back_under_its_id_without_a_question():
    _, _, _, h = make()
    tid = check(await h["put_type"](document=PACKER))["asset_type_id"]
    text = check(await h["export_type"](asset_type_id=tid))["file"]
    check(await h["delete_type"](asset_type_id=tid))
    done = await install(h, text)
    assert done["result"] == "written" and done["asset_type_id"] == tid
    assert any("revives" in w for w in done["warnings"])


async def test_ids_in_upper_and_mixed_case_survive_the_trip():
    a, _, _, ha = make()
    b, _, _, hb = make()
    document = {"name": "Migrated drive", "datapoints": [
        {"id": "SET_ACT_POSITION", "name": "Set position", "address": "DB1.DBD0"},
        {"id": "rChamberTemp1", "name": "Chamber", "address": "DB1.DBD4"}]}
    tid = check(await ha["put_type"](document=document))["asset_type_id"]
    text = check(await ha["export_type"](asset_type_id=tid))["file"]
    await install(hb, text)
    assert sorted(r["datapoint_id"] for r in latest_rows(b, "asset_type_datapoints", tid)) == [
        "SET_ACT_POSITION", "rChamberTemp1"]


async def test_a_plain_file_without_a_uuid_id_is_refused_and_nothing_is_written():
    fake, _, _, h = make()
    refused = await install(h, plain_file(CATALOG))
    assert refused["ok"] is False and refused["result"] == "refused"
    assert refused["code"] == "invalid_value" and "id" in refused["problems"][0]
    assert writes(fake) == []


# ---------------------------------------------------------------- collisions


async def test_a_file_that_is_not_a_type_document_is_refused_and_writes_nothing():
    fake, _, _, h = make()
    for text in ("- 1\n- 2\n", "hello", "type: {id: a}\n", yaml.safe_dump(
            {"type": CATALOG, "flavour": 1}), "name: x\ndatapoints: []\n"):
        refused = await install(h, text)
        assert refused["ok"] is False and refused["result"] == "refused", text
        assert refused["code"] == "invalid_value"
    assert (await install(h, 5))["code"] == "invalid_value"
    assert writes(fake) == []


async def test_a_file_larger_than_the_limit_is_refused(monkeypatch):
    fake, _, _, h = make()
    monkeypatch.setattr(typefiles, "MAX_FILE_BYTES", 200)
    refused = await install(h, preset_file())
    assert refused["code"] == "limit_exceeded" and refused["result"] == "refused"
    assert writes(fake) == []


async def test_a_preset_whose_name_or_id_the_app_bundles_is_refused():
    fake, _, _, h = make(bundled_presets=BUNDLED)
    own_id = dict(CATALOG, id="packml.unit")
    for text in (preset_file(preset="PackML"), preset_file(preset="packml"),
                 preset_file(own_id), preset_file(dict(CATALOG, id="PackML.Unit")),
                 preset_file(preset="euromap 77")):
        refused = await install(h, text)
        assert refused["code"] == "bundled_preset" and refused["result"] == "refused", text
        assert "app release" in refused["hint"]
    assert writes(fake) == []
    # another name and id are fine
    assert (await install(h, preset_file()))["result"] == "written"
    # the app's presets may also be given as a callable
    _, _, _, h2 = make(bundled_presets=lambda: [("PackML", "packml.unit")])
    assert (await install(h2, preset_file(preset="PackML")))["code"] == "bundled_preset"


async def test_a_plain_file_with_a_bundled_or_an_installed_presets_id_is_refused():
    fake, _, _, h = make(bundled_presets=BUNDLED)
    refused = await install(h, plain_file(dict(CATALOG, id="packml.unit")))
    assert refused["code"] == "bundled_preset"
    # a preset type another source installed
    await install(h, preset_file())
    refused = await install(h, plain_file(dict(CATALOG, name="Other name")))
    assert refused["code"] == "preset" and refused["result"] == "refused"
    assert "copy" in refused["hint"]
    assert fake.latest("asset_types", asset_type_id="acme.press")["name"] == "Acme press"


async def test_a_preset_file_whose_id_is_a_users_type_or_copy_is_refused_and_says_what_to_do():
    fake, _, _, h = make()
    check(await h["put_type"](document=dict(CATALOG, id="6f1c2d4e-0b7a-4c55-9d0e-3a5b8f7e2c11",
                                            name="Mine")))
    mine = "6f1c2d4e-0b7a-4c55-9d0e-3a5b8f7e2c11"
    before = len(fake.payloads)
    refused = await install(h, preset_file(dict(CATALOG, id=mine, name="Shipped")))
    assert refused["code"] == "preset" and refused["result"] == "refused"
    assert "type of your own" in refused["problems"][0] and "delete or rename" in refused["hint"]
    # a copy of a preset
    await install(h, preset_file())
    copy = check(await h["copy_type"](asset_type_id="acme.press", name="Copied"))
    refused = await install(h, preset_file(dict(CATALOG, id=copy["asset_type_id"]),
                                           preset="Acme press data"))
    assert refused["code"] == "preset" and "copy of the preset" in refused["problems"][0]
    # another preset's id
    refused = await install(h, preset_file(preset="Rival data"))
    assert refused["code"] == "preset" and "belongs to the preset" in refused["problems"][0]
    assert not any(p.get("asset_type_id") == mine for _, p in fake.payloads[before:])


async def test_a_type_name_taken_by_another_id_is_refused_for_plain_and_preset_files():
    fake, _, _, h = make()
    other = check(await h["put_type"](document=dict(CATALOG, id=None, name="Acme press")))
    before = len(fake.payloads)
    refused = await install(h, preset_file())
    assert refused["code"] == "already_exists" and refused["result"] == "refused"
    assert other["asset_type_id"] in refused["problems"][0]
    plain = dict(CATALOG, id="b6a1c2d4-0b7a-4c55-9d0e-3a5b8f7e2c22")
    refused = await install(h, plain_file(plain))
    assert refused["code"] == "already_exists" and refused["result"] == "refused"
    assert "never merges by name" in refused["hint"]
    assert len(fake.payloads) == before
    # the same file with another name goes through
    plain["name"] = "Acme press 2"
    assert (await install(h, plain_file(plain)))["result"] == "written"


# ---------------------------------------------------------------- preset files


async def test_a_machine_builders_preset_installs_read_only_and_a_newer_file_replaces_it():
    fake, _, _, h = make(validate_datapoint=driver_hook())
    dry = await install(h, preset_file(), dry_run=True)
    assert dry["result"] == "would_write" and dry["needs_confirmation"] is False
    assert dry["kind"] == "preset" and writes(fake) == []
    done = await install(h, preset_file())
    assert done["result"] == "written" and done["status"] == "applied", done
    assert (done["preset"], done["preset_version"], done["stored_preset_version"]) == (
        "Acme press data", "1", None)
    row = fake.latest("asset_types", asset_type_id="acme.press")
    assert (row["preset"], row["preset_version"], row["configured_by"]) == (
        "Acme press data", "1", config_core.IMPORTED_PRESET_LABEL)
    assert {r["configured_by"] for r in writes(fake, "asset_type_datapoints")} == {"preset_file"}
    got = check(await h["get_type"](asset_type_id="acme.press"))
    assert got["preset_type"] is True
    assert check(await h["put_type"](document=got["yaml"]))["code"] == "preset"
    assert check(await h["delete_type"](asset_type_id="acme.press"))["code"] == "preset"

    # the same version and an older one change nothing
    before = len(fake.payloads)
    assert (await install(h, preset_file()))["result"] == "unchanged"
    _, written = await install_all(h, preset_file(catalog_v2(), "2"))
    assert written["result"] == "written"
    after_v2 = len(fake.payloads)
    ignored = await install(h, preset_file(version="1"))
    assert ignored["result"] == "ignored" and ignored["older_version"] is True
    assert ignored["stored_preset_version"] == "2" and len(fake.payloads) == after_v2
    assert before < after_v2


async def test_the_same_version_with_other_content_changes_nothing():
    fake, _, _, h = make()
    await install(h, preset_file())
    before = len(fake.payloads)
    ignored = await install(h, preset_file(catalog_v2(), "1"))
    assert ignored["result"] == "ignored" and ignored["same_version_differs"] is True
    assert ignored["ok"] is True and ignored["status"] == "no_change"
    assert "raises preset_version" in ignored["hint"] and len(fake.payloads) == before


async def test_a_newer_preset_file_replaces_the_type_and_leaves_copies_outdated():
    fake, _, _, h = make(validate_datapoint=driver_hook())
    await install(h, preset_file())
    copy = check(await h["copy_type"](asset_type_id="acme.press", name="Line 2 press"))
    cid = copy["asset_type_id"]
    plc = check(await h["create_connection"](fields={"name": "PLC", "driver": "s7",
                                                     "host": "10.0.0.1"}))["connection_id"]
    on_preset = check(await h["create_asset"](fields={
        "name": "Press 1", "connection_id": plc, "asset_type_id": "acme.press"}))["asset_id"]
    on_copy = check(await h["create_asset"](fields={
        "name": "Press 2", "connection_id": plc, "asset_type_id": cid}))["asset_id"]
    snapshot = {t: [dict(r) for r in fake.rows(t)] for t in (
        "asset_instances", "asset_datapoints")}
    copy_rows = tidy(latest_rows(fake, "asset_type_datapoints", cid))

    text = preset_file(catalog_v2(), "2")
    dry = await install(h, text, dry_run=True)
    assert dry["result"] == "would_write" and dry["needs_confirmation"] is True
    assert [a["asset_id"] for a in dry["affected_assets"]] == [on_preset]
    assert dry["outdated_copies"] == [{"asset_type_id": cid, "name": "Line 2 press",
                                       "preset_version": "1"}]
    assert (await install(h, text))["code"] == "confirmation_required"
    done = await install(h, text, confirm=dry["confirm"])
    assert done["result"] == "written" and done["stored_preset_version"] == "1", done
    assert done["datapoints"] == {"added": ["mode"], "changed": ["state"],
                                  "removed": ["speed"], "unchanged": 1}
    assert [c["asset_type_id"] for c in done["outdated_copies"]] == [cid]
    # the copy, its machine and the other rows are as they were
    assert tidy(latest_rows(fake, "asset_type_datapoints", cid)) == copy_rows
    for table, rows in snapshot.items():
        assert fake.rows(table) == rows
    got = check(await h["get_type"](asset_type_id=cid))
    assert got["preset_outdated"] is True and got["preset_installed_version"] == "2"
    assert on_copy and check(await h["get_asset"](asset_id=on_copy))["asset_type"][
        "preset_outdated"] is True


async def test_a_version_that_would_break_a_machine_on_the_preset_is_refused_with_the_reach():
    fake, _, _, h = make(validate_datapoint=driver_hook())
    await install(h, preset_file())
    plc = check(await h["create_connection"](fields={"name": "PLC", "driver": "s7",
                                                     "host": "10.0.0.1"}))["connection_id"]
    check(await h["create_asset"](fields={"name": "Press 1", "connection_id": plc,
                                          "asset_type_id": "acme.press"}))
    broken = catalog_v2()
    broken["datapoints"][2]["address"] = "ns=3;s=Mode"
    before = len(fake.payloads)
    refused = await install(h, preset_file(broken, "2"), dry_run=True)
    assert refused["ok"] is False and refused["result"] == "refused"
    assert refused["code"] == "validation_error"
    assert refused["affected_assets"][0]["breaks"] == ["mode"]
    refused = await install(h, preset_file(broken, "2"))
    assert refused["result"] == "refused" and len(fake.payloads) == before
    assert fake.latest("asset_types", asset_type_id="acme.press")["preset_version"] == "1"


async def test_preset_ids_may_be_mixed_case_and_a_type_row_is_written_last():
    fake, _, _, h = make()
    document = dict(CATALOG, id="Acme.Press_L2", datapoints=[
        {"id": "ACT_SPEED", "name": "Speed", "address": "DB1.DBD6", "data_type": "REAL"}])
    done = await install(h, preset_file(document))
    assert done["result"] == "written" and done["asset_type_id"] == "Acme.Press_L2"
    assert fake.payloads[-1][0] == "asset_types"
    assert latest_rows(fake, "asset_type_datapoints", "Acme.Press_L2")[0][
        "datapoint_id"] == "ACT_SPEED"


async def test_a_copy_exported_and_given_a_preset_name_ships_as_a_preset_without_its_origin():
    a, _, _, ha = make()
    b, _, _, hb = make()
    await install(ha, preset_file())
    cid = check(await ha["copy_type"](asset_type_id="acme.press",
                                      name="Builder's variant"))["asset_type_id"]
    body = yaml.safe_load(check(await ha["export_type"](asset_type_id=cid))["file"])
    body["type"]["id"] = "acme.variant"
    body["preset"], body["preset_version"] = "Acme variants", "1"
    done = await install(hb, yaml.safe_dump(body, sort_keys=False))
    assert done["result"] == "written" and done["kind"] == "preset", done
    assert any("were dropped" in w for w in done["warnings"])
    row = b.latest("asset_types", asset_type_id="acme.variant")
    assert (row["preset"], row["preset_version"]) == ("Acme variants", "1")


def test_import_type_never_holds_the_lock_it_needs_twice():
    # import_type takes cfg.lock itself (write_preset_type does too); a
    # wrapper that held it as well would hang
    from config_core.model import _OPERATIONS
    assert _OPERATIONS["import_type"][2] is False
    assert _OPERATIONS["export_type"][2] is False
