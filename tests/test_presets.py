"""3.2: preset types. A preset's own types are loaded by the app
(write_preset_type) with fixed ids, ``preset``, ``preset_version`` and
``configured_by: preset``, and are read-only for the tools. A newer version
replaces them, the same version writes nothing, an older one is ignored. A
user's copy (copy_type) records the preset and version it was made from
(D16), stays as it is when a newer version is loaded, and the tools say that
it was made from an older version."""

import pytest
import yaml

import config_core
from config_core import write_preset_type
from config_core.model import write_preset_type as load
from config_core.model_rows import compare_versions, is_preset_copy, is_preset_row
from test_asset_model import DEVICE_KEY, check, make, seed, writes
from test_inherited_validation import driver_hook

# A small invented preset: one type, three datapoints, OPC UA-like
# addresses that the standard fixes, given as S7 addresses here so the
# test hook (driver_hook) can judge them on an S7 connection.
V1 = {
    "id": "demo.unit",
    "name": "Demo unit",
    "description": "Demo standard, unit interface",
    "datapoints": [
        {"id": "state", "name": "State", "address": "DB1.DBW0", "data_type": "INT",
         "values": {"1": "idle", "2": "execute"}},
        {"id": "count", "name": "Count", "address": "DB1.DBD2", "data_type": "DINT"},
        {"id": "speed", "name": "Speed", "address": "DB1.DBD6", "data_type": "REAL"},
    ],
}


def v2():
    """Version 2: state changed, speed removed, mode added."""
    document = yaml.safe_load(yaml.safe_dump(V1))
    document["datapoints"] = [
        {"id": "state", "name": "State", "address": "DB1.DBW0", "data_type": "INT",
         "values": {"1": "idle", "2": "execute", "3": "held"}},
        {"id": "count", "name": "Count", "address": "DB1.DBD2", "data_type": "DINT"},
        {"id": "mode", "name": "Mode", "address": "DB1.DBW10", "data_type": "INT"},
    ]
    return document


async def _load(store, config, document=V1, version="1", **kwargs):
    return check(await load(store, config, document, "Demo", version, **kwargs))


def _live_ids(fake, tid):
    latest = {}
    for row in fake.rows("asset_type_datapoints"):
        if row.get("asset_type_id") == tid:
            latest[row["datapoint_id"]] = row
    return sorted(k for k, r in latest.items() if not r.get("deleted"))


def test_the_version():
    """The package and pyproject.toml name the same version; a release
    changes both and nothing here."""
    import pathlib
    import re
    text = (pathlib.Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
    declared = re.search(r'^version = "([^"]+)"', text, re.M).group(1)
    assert config_core.__version__ == declared


@pytest.mark.parametrize("a, b, expected", [
    ("1", "2", -1), ("2", "1", 1), ("1", "1.0", 0), ("1.9", "1.10", -1),
    ("v2", "2", 0), ("1.0rc1", "1.0", -1), ("2024.1", "2023.12", 1),
    ("1.0.1", "1.0", 1), ("3.0", "3.0", 0),
])
def test_preset_versions_compare_part_by_part(a, b, expected):
    assert compare_versions(a, b) == expected


def test_which_rows_are_a_presets_own_and_which_are_copies():
    shipped = {"preset": "Demo", "preset_version": "1", "configured_by": "preset"}
    assert is_preset_row(shipped) and not is_preset_copy(shipped)
    # rows a 3.0 or 3.1 loader wrote with another configured_by, or none,
    # stay the preset's own
    for by in (None, "gateway", "migration"):
        assert is_preset_row({**shipped, "configured_by": by})
    for by in ("agent", "board"):
        row = {**shipped, "configured_by": by}
        assert is_preset_copy(row) and not is_preset_row(row)
    assert not is_preset_row({"preset": None, "configured_by": "preset"})
    assert not is_preset_copy({"preset": "", "configured_by": "agent"})


# ---------------------------------------------------------- loading


async def test_a_preset_loads_with_its_fixed_id_and_the_same_version_writes_nothing():
    fake, store, config, h = make()
    response = await _load(store, config)
    assert response["status"] == "applied" and response["created"], response
    assert (response["preset"], response["preset_version"]) == ("Demo", "1")
    assert response["stored_preset_version"] is None and response["outdated_copies"] == []
    row = fake.latest("asset_types", asset_type_id="demo.unit")
    assert (row["preset"], row["preset_version"], row["configured_by"]) == ("Demo", "1", "preset")
    assert {r["configured_by"] for r in writes(fake, "asset_type_datapoints")} == {"preset"}
    # the type row, which carries the version, is written last
    assert fake.payloads[-1][0] == "asset_types"
    before = len(fake.payloads)
    again = await _load(store, config)
    assert again["status"] == "no_change" and len(fake.payloads) == before
    assert again["stored_preset_version"] == "1" and "warnings" not in again
    # read-only for the tools
    got = check(await h["get_type"](asset_type_id="demo.unit"))
    assert got["preset_type"] is True and "preset_types" not in got
    assert check(await h["put_type"](document=got["yaml"]))["code"] == "preset"
    assert check(await h["delete_type"](asset_type_id="Demo unit"))["code"] == "preset"
    (listed,) = check(await h["list_types"]())["asset_types"]
    assert listed["preset_type"] is True and "preset_outdated" not in listed


async def test_a_newer_version_replaces_the_rows_and_assets_on_the_preset_follow():
    fake, store, config, h = make(validate_datapoint=driver_hook())
    await _load(store, config)
    plc = check(await h["create_connection"](fields={"name": "PLC", "driver": "s7",
                                                     "host": "10.0.0.1"}))["connection_id"]
    asset = check(await h["create_asset"](fields={
        "name": "Unit 1", "connection_id": plc, "asset_type_id": "demo.unit"}))["asset_id"]
    preview = await _load(store, config, v2(), "2", dry_run=True)
    assert preview["status"] == "dry_run", preview
    response = await _load(store, config, v2(), "2")
    assert response["status"] == "applied", response
    assert response["datapoints"] == {"added": ["mode"], "changed": ["state"],
                                      "removed": ["speed"], "unchanged": 1}
    assert response["type_changes"] == {"preset_version": {"from": "1", "to": "2"}}
    assert response["stored_preset_version"] == "1"
    # the asset on the preset's type is reached and follows
    (reach,) = response["affected_assets"]
    assert reach["asset_id"] == asset and reach["breaks"] == []
    assert reach["datapoints"] == {"added": ["mode"], "changed": ["state"],
                                   "removed": ["speed"]}
    removed = fake.latest("asset_type_datapoints", asset_type_id="demo.unit",
                          datapoint_id="speed")
    assert removed["deleted"] is True
    assert _live_ids(fake, "demo.unit") == ["count", "mode", "state"]
    assert fake.payloads[-1][0] == "asset_types"
    assert fake.latest("asset_types", asset_type_id="demo.unit")["preset_version"] == "2"


async def test_an_older_version_is_ignored():
    fake, store, config, _h = make()
    await _load(store, config, v2(), "2")
    before = len(fake.payloads)
    response = await _load(store, config, V1, "1")
    assert response["ok"] is True and response["status"] == "no_change", response
    assert response["older_version"] is True and response["stored_preset_version"] == "2"
    assert len(fake.payloads) == before
    assert _live_ids(fake, "demo.unit") == ["count", "mode", "state"]


async def test_a_version_that_breaks_an_asset_on_the_preset_is_refused_with_the_reach():
    fake, store, config, h = make(validate_datapoint=driver_hook())
    await _load(store, config)
    plc = check(await h["create_connection"](fields={"name": "PLC", "driver": "s7",
                                                     "host": "10.0.0.1"}))["connection_id"]
    check(await h["create_asset"](fields={"name": "Unit 1", "connection_id": plc,
                                          "asset_type_id": "demo.unit"}))
    document = v2()
    document["datapoints"][2]["address"] = "ns=3;s=Mode"
    before = len(fake.payloads)
    response = await _load(store, config, document, "2")
    assert response["code"] == "validation_error", response
    assert response["affected_assets"][0]["breaks"] == ["mode"]
    assert response["preset_version"] == "2" and response["stored_preset_version"] == "1"
    assert len(fake.payloads) == before
    assert fake.latest("asset_types", asset_type_id="demo.unit")["preset_version"] == "1"


async def test_a_load_that_stops_midway_is_completed_by_the_next_load():
    fake, store, config, h = make()
    await _load(store, config)
    count = {"n": 0}

    def stop_after_two(table, row):
        count["n"] += 1
        if count["n"] == 2:
            fake.fail_next("append_to_table")
    fake.on_append(stop_after_two)
    failed = await _load(store, config, v2(), "2")
    fake.on_append(None)
    assert failed["status"] == "failed" and failed["code"] == "write_failed", failed
    assert [w["table"] for w in failed["not_written"]][-1] == "asset_types"
    # the version did not move: the stored rows are half of version 2
    assert fake.latest("asset_types", asset_type_id="demo.unit")["preset_version"] == "1"
    assert fake.reported[-1]["level"] == "warn"
    # the next load of version 2 sees it as newer and writes the rest
    healed = await _load(store, config, v2(), "2")
    assert healed["status"] == "applied", healed
    assert healed["stored_preset_version"] == "1"
    assert _live_ids(fake, "demo.unit") == ["count", "mode", "state"]
    assert fake.latest("asset_types", asset_type_id="demo.unit")["preset_version"] == "2"
    assert (await _load(store, config, v2(), "2"))["status"] == "no_change"


async def test_a_first_load_that_stopped_before_its_type_row_leaves_no_datapoint_behind():
    fake, store, config, h = make()
    count = {"n": 0}

    def stop_before_the_type_row(table, row):
        count["n"] += 1
        if count["n"] == 3:
            fake.fail_next("append_to_table")
    fake.on_append(stop_before_the_type_row)
    failed = await _load(store, config)
    fake.on_append(None)
    assert failed["status"] == "failed"
    assert fake.latest("asset_types", asset_type_id="demo.unit") is None
    assert check(await h["list_types"]())["asset_types"] == []
    # version 2 drops speed, which the stopped load wrote: it is deleted
    response = await _load(store, config, v2(), "2")
    assert response["status"] == "applied" and response["created"], response
    assert response["datapoints"]["removed"] == ["speed"]
    assert _live_ids(fake, "demo.unit") == ["count", "mode", "state"]


async def test_a_newer_version_written_by_another_loader_meanwhile_wins():
    fake, store, config, _h = make()
    await _load(store, config)
    reads = {"n": 0}
    original = fake.getHistory

    async def get_history(table, params):
        if table == "asset_types":
            reads["n"] += 1
            if reads["n"] == 2:       # after the plan, before the write
                seed(fake, "asset_types", authid="device-2", asset_type_id="demo.unit",
                     name="Demo unit", preset="Demo", preset_version="3",
                     configured_by="preset", deleted=False)
        return await original(table, params)
    fake.getHistory = get_history
    before = len(fake.payloads)
    response = await _load(store, config, v2(), "2")
    assert response["status"] == "no_change" and response["older_version"], response
    assert response["stored_preset_version"] == "3" and len(fake.payloads) == before


async def test_the_seam_writes_a_presets_rows_as_the_presets_whoever_calls_it():
    fake, _store, _config, h = make()
    response = await write_preset_type(fake, V1, preset="Demo", preset_version="1",
                                       configured_by="agent", device_key=DEVICE_KEY)
    assert response["status"] == "applied", response
    assert "configured_by 'agent'" in response["warnings"][-1]
    assert {r["configured_by"] for r in writes(fake, "asset_types")
            + writes(fake, "asset_type_datapoints")} == {"preset"}
    assert check(await h["delete_type"](asset_type_id="demo.unit"))["code"] == "preset"
    # another label is kept, and still marks the preset's own rows
    response = await write_preset_type(fake, v2(), preset="Demo", preset_version="2",
                                       configured_by="gateway", device_key=DEVICE_KEY)
    assert fake.latest("asset_types", asset_type_id="demo.unit")["configured_by"] == "gateway"
    assert check(await h["get_type"](asset_type_id="demo.unit"))["preset_type"] is True


async def test_preset_rows_of_31_stay_read_only():
    fake, _store, _config, h = make()
    seed(fake, "asset_types", asset_type_id="old.unit", name="Old unit", preset="Demo",
         preset_version="1", deleted=False)                      # no configured_by
    seed(fake, "asset_type_datapoints", asset_type_id="old.unit", datapoint_id="state",
         name="State", deleted=False, configured_by="preset")
    got = check(await h["get_type"](asset_type_id="old.unit"))
    assert got["preset_type"] is True
    assert check(await h["put_type"](document=got["yaml"]))["code"] == "preset"


# ---------------------------------------------------------- copies


async def test_a_copy_records_its_preset_and_a_newer_version_never_changes_it():
    fake, store, config, h = make(validate_datapoint=driver_hook())
    await _load(store, config)
    copy = check(await h["copy_type"](asset_type_id="Demo unit", name="Line 2 unit"))
    assert copy["status"] == "applied", copy
    cid = copy["asset_type_id"]
    assert copy["type_changes"]["preset"] == {"from": None, "to": "Demo"}
    assert "never changes it" in copy["hint"]
    row = fake.latest("asset_types", asset_type_id=cid)
    assert (row["preset"], row["preset_version"], row["configured_by"]) == ("Demo", "1", "agent")
    plc = check(await h["create_connection"](fields={"name": "PLC", "driver": "s7",
                                                     "host": "10.0.0.1"}))["connection_id"]
    asset = check(await h["create_asset"](fields={
        "name": "Line 2", "connection_id": plc, "asset_type_id": cid}))["asset_id"]
    check(await h["set_asset_datapoints"](asset_id=asset, datapoints=[
        {"id": "count", "unit": "pcs"}]))
    got = check(await h["get_type"](asset_type_id=cid))
    assert (got["preset_type"], got["preset_installed_version"], got["preset_outdated"]) == (
        False, "1", False)
    snapshot = {table: [dict(r) for r in fake.rows(table)] for table in (
        "asset_types", "asset_type_datapoints", "asset_instances", "asset_datapoints")}

    before = len(fake.payloads)
    response = await _load(store, config, v2(), "2")
    assert response["status"] == "applied", response
    assert response["affected_count"] == 0
    assert response["outdated_copies"] == [{"asset_type_id": cid, "name": "Line 2 unit",
                                            "preset_version": "1"}]
    # nothing of the copy or its asset was written
    assert {p.get("asset_type_id") for _, p in fake.payloads[before:]} == {"demo.unit"}
    for table in ("asset_instances", "asset_datapoints"):
        assert fake.rows(table) == snapshot[table]
    copy_rows = [r for r in fake.rows("asset_type_datapoints") if r["asset_type_id"] == cid]
    assert copy_rows == [r for r in snapshot["asset_type_datapoints"]
                         if r["asset_type_id"] == cid]
    assert _live_ids(fake, cid) == ["count", "speed", "state"]

    # the tools say the copy was made from an older version
    got = check(await h["get_type"](asset_type_id=cid))
    assert (got["preset_type"], got["preset_installed_version"], got["preset_outdated"]) == (
        False, "2", True)
    assert got["preset_types"] == [{"asset_type_id": "demo.unit", "name": "Demo unit",
                                    "preset_version": "2"}]
    assert "Version '2' of the preset is installed" in got["hint"]
    assert yaml.safe_load(got["yaml"])["preset_version"] == "1"
    listed = {t["asset_type_id"]: t for t in check(await h["list_types"]())["asset_types"]}
    assert listed[cid]["preset_version"] == "1" and listed[cid]["preset_outdated"] is True
    assert listed[cid]["preset_installed_version"] == "2"
    assert listed["demo.unit"]["preset_type"] is True
    typed = check(await h["get_asset"](asset_id=asset))["asset_type"]
    assert (typed["preset_version"], typed["preset_outdated"]) == ("1", True)


async def test_a_copy_changes_like_any_type_but_keeps_its_origin():
    fake, store, config, h = make()
    await _load(store, config)
    cid = check(await h["copy_type"](asset_type_id="demo.unit", name="Mine"))["asset_type_id"]
    got = check(await h["get_type"](asset_type_id=cid))
    # written back as read, the copy's preset keys are kept: nothing written
    assert check(await h["put_type"](document=got["yaml"]))["status"] == "no_change"
    document = yaml.safe_load(got["yaml"])
    document["datapoints"].append({"name": "Extra", "address": "DB1.DBW20"})
    assert check(await h["put_type"](document=document))["status"] == "applied"
    # left out, they stay as well
    document.pop("preset"), document.pop("preset_version")
    document["description"] = "changed"
    assert check(await h["put_type"](document=document))["status"] == "applied"
    row = fake.latest("asset_types", asset_type_id=cid)
    assert (row["preset"], row["preset_version"]) == ("Demo", "1")
    # never set or changed by put_type
    document.update(preset="Demo", preset_version="2")
    assert check(await h["put_type"](document=document))["code"] == "preset"
    fresh = {"name": "Other", "preset": "Demo", "preset_version": "1", "datapoints": []}
    assert check(await h["put_type"](document=fresh))["code"] == "preset"
    # a copy of the copy records the same preset
    again = check(await h["copy_type"](asset_type_id=cid, name="Mine 2"))
    row = fake.latest("asset_types", asset_type_id=again["asset_type_id"])
    assert (row["preset"], row["preset_version"]) == ("Demo", "1")
    # a copy of a user's own type records none
    plain = check(await h["put_type"](document={"name": "Plain", "datapoints": []}))
    other = check(await h["copy_type"](asset_type_id=plain["asset_type_id"], name="Plain 2"))
    assert not fake.latest("asset_types", asset_type_id=other["asset_type_id"]).get("preset")
    assert "preset_type" not in check(await h["get_type"](asset_type_id="Plain 2"))
    # the loader never takes a copy's id; a copy can be deleted and revived
    refused = await _load(store, config, {**V1, "id": cid}, "1")
    assert refused["code"] == "preset"
    deleted = check(await h["delete_type"](asset_type_id=cid))
    assert deleted["status"] == "deleted", deleted
    revived = check(await h["put_type"](document=deleted["previous_yaml"]))
    assert revived["status"] == "applied", revived
    row = fake.latest("asset_types", asset_type_id=cid)
    assert (row["preset"], row["preset_version"], row["deleted"]) == ("Demo", "1", False)
    assert check(await h["get_type"](asset_type_id=cid))["preset_type"] is False
