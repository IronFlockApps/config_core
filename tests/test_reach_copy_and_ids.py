"""3.1: what a type change reaches, copying a type, an asset's deviations,
ids in upper or mixed case given in a document, and own rows removed so a
later partial write cannot bring them back."""

import re
import uuid

import yaml

import config_core
from config_core import EXPLICIT_DATAPOINT_ID_PATTERN, MODEL_TOPICS
from test_asset_model import DEVICE_KEY, check, make, new_type, seed, seed_connection, writes
from test_inherited_validation import S7_TYPE, driver_hook, modbus_connection

PRESS = """
name: Press
datapoints:
  - {name: State, address: "DB{db}.DBW0", data_type: INT}
  - {name: Count, address: "DB{db}.DBD2", data_type: DINT, unit: pcs}
  - {name: Speed, address: "DB{db}.DBD6", data_type: REAL, unit: rpm}
"""


async def _asset(h, name, connection_id, tid, db, datapoints=None):
    response = check(await h["create_asset"](
        fields={"name": name, "connection_id": connection_id, "asset_type_id": tid,
                "address_params": {"db": db}},
        datapoints=datapoints))
    assert response["status"] == "applied", response
    return response["asset_id"]


def _edited(document, **changes):
    """The type document with each datapoint's keys changed by id."""
    doc = yaml.safe_load(document)
    for dp in doc["datapoints"]:
        dp.update(changes.get(dp["id"], {}))
    return doc


def test_the_version_and_the_new_topic():
    assert config_core.__version__.split(".")[:1] == ["3"]
    assert MODEL_TOPICS["copy_type"] == "app_asset_types.copy"
    assert EXPLICIT_DATAPOINT_ID_PATTERN == r"^[A-Za-z0-9_]{1,64}$"


# ------------------------------------------------- what a type change reaches


async def test_a_type_changes_dry_run_names_every_asset_it_reaches_and_how():
    fake, _, _, h = make()
    tid = await new_type(h, PRESS)
    plc = seed_connection(fake)
    a = await _asset(h, "Press A", plc, tid, 1)
    # Press B says its own unit for count: a change of count's unit does
    # not reach it; its own row over speed keeps speed when the type drops it
    b = await _asset(h, "Press B", plc, tid, 2, datapoints=[
        {"id": "count", "unit": "pieces"}, {"id": "speed", "name": "Speed", "address": "DB2.DBD6",
                                            "data_type": "REAL"}])
    # Press C has no connection: reached, but nothing collects it
    c = check(await h["create_asset"](fields={"name": "Press C", "asset_type_id": tid,
                                              "address_params": {"db": 3}}))["asset_id"]
    got = check(await h["get_type"](asset_type_id=tid))
    doc = _edited(got["yaml"], count={"unit": "cartons"})
    doc["datapoints"] = [dp for dp in doc["datapoints"] if dp["id"] != "speed"]
    doc["datapoints"].append({"name": "Temp", "address": "DB{db}.DBD{offset}",
                              "data_type": "REAL"})
    before = len(fake.payloads)
    preview = check(await h["put_type"](document=doc, dry_run=True))
    assert preview["status"] == "dry_run" and len(fake.payloads) == before
    assert preview["datapoints"]["added"] == ["temp"]
    assert preview["affected_count"] == 3 and "affected_truncated" not in preview
    reach = {r["name"]: r for r in preview["affected_assets"]}
    assert reach["Press A"] == {
        "asset_id": a, "name": "Press A", "connection_id": plc, "gateway_id": DEVICE_KEY,
        "collected": True,
        "datapoints": {"added": ["temp"], "changed": ["count"], "removed": ["speed"]},
        "unchanged_by_own_rows": [], "kept_by_own_rows": [], "missing_params": ["offset"],
        "breaks": [], "fails_already": []}
    assert reach["Press B"]["asset_id"] == b
    assert reach["Press B"]["datapoints"] == {"added": ["temp"], "changed": [], "removed": []}
    assert reach["Press B"]["unchanged_by_own_rows"] == ["count"]
    assert reach["Press B"]["kept_by_own_rows"] == ["speed"]
    assert reach["Press C"]["asset_id"] == c and reach["Press C"]["collected"] is False
    assert reach["Press C"]["gateway_id"] is None
    assert any("keeps speed through its own row" in w for w in preview["warnings"])
    # a change of the name alone reaches every asset too, without datapoints
    doc = yaml.safe_load(got["yaml"])
    doc["name"] = "Press P2"
    preview = check(await h["put_type"](document=doc, dry_run=True))
    assert preview["affected_count"] == 3
    assert all(r["datapoints"] == {"added": [], "changed": [], "removed": []}
               for r in preview["affected_assets"])
    # writing what is stored reaches nobody and says nothing about assets
    same = check(await h["put_type"](document=got["yaml"]))
    assert same["status"] == "no_change" and "affected_assets" not in same


async def test_a_change_that_breaks_an_asset_is_refused_with_what_it_reaches():
    fake, _, _, h = make(validate_datapoint=driver_hook())
    tid = await new_type(h, S7_TYPE)
    s7, modbus = seed_connection(fake), modbus_connection(fake)
    await _asset(h, "Press S7", s7, tid, 1)
    # a machine of the type on a Modbus line, with its own addresses
    await _asset(h, "Press Modbus", modbus, tid, 2, datapoints=[
        {"id": "state", "address": "holding:0"}, {"id": "count", "address": "holding:2"}])
    got = check(await h["get_type"](asset_type_id=tid))
    # a new datapoint with an S7 address breaks the Modbus machine only
    doc = yaml.safe_load(got["yaml"])
    doc["datapoints"].append({"name": "Speed", "address": "DB{db}.DBD6", "data_type": "REAL"})
    refused = check(await h["put_type"](document=doc, dry_run=True))
    assert refused["code"] == "validation_error"
    assert refused["failing_assets"] == [
        {"asset_id": refused["failing_assets"][0]["asset_id"], "name": "Press Modbus",
         "datapoints": ["speed"]}]
    assert refused["affected_count"] == 2
    first, second = refused["affected_assets"]
    assert (first["name"], first["breaks"]) == ("Press Modbus", ["speed"])   # broken first
    assert (second["name"], second["breaks"]) == ("Press S7", [])
    assert second["datapoints"]["added"] == ["speed"]
    # the way out the hint names: an own row on that machine, then the change
    own = check(await h["set_asset_datapoints"](asset_id="Press Modbus", datapoints=[
        {"id": "speed", "name": "Speed", "address": "holding:6"}]))
    assert own["status"] == "applied", own
    applied = check(await h["put_type"](document=doc))
    assert applied["status"] == "applied", applied
    assert {r["name"]: r["breaks"] for r in applied["affected_assets"]} == {
        "Press Modbus": [], "Press S7": []}


async def test_the_reach_is_capped_at_a_hundred_assets():
    fake, _, _, h = make()
    tid = await new_type(h, PRESS)
    plc = seed_connection(fake)
    for n in range(105):
        seed(fake, "asset_instances", asset_id=str(uuid.uuid4()), name=f"Press {n:03}",
             connection_id=plc, asset_type_id=tid, address_params={"db": n}, deleted=False)
    got = check(await h["get_type"](asset_type_id=tid))
    preview = check(await h["put_type"](
        document=_edited(got["yaml"], count={"unit": "cartons"}), dry_run=True))
    assert preview["affected_count"] == 105 and preview["affected_truncated"] is True
    assert len(preview["affected_assets"]) == 100


# ---------------------------------------------------------------- copy_type


async def test_a_copy_is_a_type_of_its_own():
    fake, _, _, h = make()
    tid = await new_type(h, PRESS)
    plc = seed_connection(fake)
    await _asset(h, "Press A", plc, tid, 1)
    before = len(fake.payloads)
    preview = check(await h["copy_type"](asset_type_id="Press", name="Press, line 2",
                                         dry_run=True))
    assert preview["status"] == "dry_run" and len(fake.payloads) == before
    assert preview["copied_from"]["asset_type_id"] == tid
    assert preview["affected_count"] == 0           # nothing uses the copy yet
    copy = check(await h["copy_type"](asset_type_id=tid, name="Press, line 2",
                                      description="the second line's presses"))
    assert copy["status"] == "applied" and copy["created"] is True, copy
    cid = copy["asset_type_id"]
    assert cid != tid and uuid.UUID(cid)
    # the same datapoint ids, none generated, under the copy's own rows
    assert sorted(copy["datapoints"]["added"]) == ["count", "speed", "state"]
    assert "generated_ids" not in copy
    assert {p["asset_type_id"] for p in writes(fake, "asset_type_datapoints")[-3:]} == {cid}
    source = yaml.safe_load(check(await h["get_type"](asset_type_id=tid))["yaml"])
    copied = yaml.safe_load(check(await h["get_type"](asset_type_id=cid))["yaml"])
    assert copied["datapoints"] == source["datapoints"]
    assert copied["description"] == "the second line's presses"
    # independent: changing the copy leaves the source and its assets alone
    changed = check(await h["put_type"](document=_edited(
        check(await h["get_type"](asset_type_id=cid))["yaml"], count={"unit": "cartons"})))
    assert changed["status"] == "applied" and changed["affected_count"] == 0
    assert yaml.safe_load(check(await h["get_type"](asset_type_id=tid))["yaml"]) == source
    # and deleting the source (once unused) leaves the copy
    check(await h["delete_asset"](asset_id="Press A"))
    assert check(await h["delete_type"](asset_type_id=tid))["status"] == "deleted"
    assert check(await h["get_type"](asset_type_id=cid))["datapoint_count"] == 3


async def test_copying_a_preset_and_what_copy_type_refuses():
    fake, _, _, h = make()
    seed(fake, "asset_types", asset_type_id="packml", name="PackML", preset="PackML",
         preset_version="3.0", deleted=False, configured_by="preset")
    seed(fake, "asset_type_datapoints", asset_type_id="packml", datapoint_id="UnitState",
         name="Unit state", address="ns=3;s=UnitState", deleted=False, configured_by="preset")
    copy = check(await h["copy_type"](asset_type_id="PackML", name="Filler PackML"))
    assert copy["status"] == "applied", copy
    assert copy["copied_from"] == {"asset_type_id": "packml", "name": "PackML",
                                   "preset": "PackML", "preset_version": "3.0"}
    # the copy records the preset it was made from (3.2, D16), but is not a
    # preset type: it can be changed, and keeps the preset's datapoint ids
    row = fake.latest("asset_types", asset_type_id=copy["asset_type_id"])
    assert (row["preset"], row["preset_version"], row["configured_by"]) == (
        "PackML", "3.0", "agent")
    got = check(await h["get_type"](asset_type_id=copy["asset_type_id"]))
    assert got["preset_type"] is False and got["preset_outdated"] is False
    assert yaml.safe_load(got["yaml"])["preset"] == "PackML"
    assert yaml.safe_load(got["yaml"])["datapoints"][0]["id"] == "UnitState"
    assert check(await h["put_type"](document=_edited(
        got["yaml"], UnitState={"unit": "state"})))["status"] == "applied"
    # refusals: no name, a name in use, a deleted or unknown source
    assert check(await h["copy_type"](asset_type_id="packml"))["code"] == "invalid_name"
    assert check(await h["copy_type"](asset_type_id="packml",
                                      name="PackML"))["code"] == "already_exists"
    assert check(await h["copy_type"](asset_type_id="nope",
                                      name="X"))["code"] == "not_found"
    check(await h["delete_type"](asset_type_id=copy["asset_type_id"]))
    refused = check(await h["copy_type"](asset_type_id=copy["asset_type_id"], name="Y"))
    assert refused["code"] == "not_found" and "deleted" in refused["problems"][0]


# ------------------------------------------------- an asset's deviations


async def test_get_asset_tells_overrides_from_added_datapoints():
    fake, _, _, h = make()
    tid = await new_type(h, PRESS)
    plc = seed_connection(fake)
    await _asset(h, "Press A", plc, tid, 1, datapoints=[
        {"id": "count", "unit": "pieces", "word_order": "little"},
        {"id": "state", "data_type": "INT"},                 # as the type says
        {"id": "speed", "change_detection": True},            # recording only
        {"name": "Oil temp", "address": "DB1.DBD20", "data_type": "REAL"}])
    got = check(await h["get_asset"](asset_id="Press A"))
    deviations = {d["id"]: d for d in got["deviations"]}
    assert deviations["count"] == {"id": "count", "kind": "overrides", "columns": {
        "unit": {"type": "pcs", "asset": "pieces"},
        "protocol": {"type": None, "asset": {"word_order": "little"}}}}
    assert deviations["state"] == {"id": "state", "kind": "same_as_type", "columns": {}}
    assert deviations["speed"]["kind"] == "same_as_type"
    assert deviations["oil_temp"]["kind"] == "added"
    assert deviations["oil_temp"]["columns"]["address"] == {"type": None, "asset": "DB1.DBD20"}
    # an asset without a type: its rows are its own list
    check(await h["create_asset"](fields={"name": "Lone", "connection_id": plc}, datapoints=[
        {"name": "Level", "address": "DB9.DBW0", "data_type": "INT"}]))
    (only,) = check(await h["get_asset"](asset_id="Lone"))["deviations"]
    assert only["kind"] == "own"


async def test_a_removed_own_row_cannot_come_back_through_a_partial_write():
    fake, _, _, h = make()
    tid = await new_type(h, PRESS)
    plc = seed_connection(fake)
    aid = await _asset(h, "Press A", plc, tid, 1, datapoints=[
        {"id": "count", "address": "DB1.DBD40", "unit": "pieces", "change_detection": True}])
    removed = check(await h["set_asset_datapoints"](asset_id=aid, datapoints=[
        {"id": "count", "deleted": True}]))
    assert removed["datapoints"]["removed"] == ["count"]
    payload = writes(fake, "asset_datapoints")[-1]
    assert payload["deleted"] is True
    assert payload["address"] is None and payload["unit"] is None
    assert payload["change_detection"] is None and payload["protocol"] is None
    # a board form saving only the recording revives the row: nothing of
    # the removed deviation carries over
    seed(fake, "asset_datapoints", authid="board-user", asset_id=aid, datapoint_id="count",
         change_detection=True, deleted=False, configured_by="board")
    row = fake.latest("asset_datapoints", asset_id=aid, datapoint_id="count")
    assert row.get("address") is None and row.get("unit") is None
    (count,) = check(await h["get_asset"](asset_id=aid))["deviations"]
    assert count["kind"] == "same_as_type"


# ------------------------------------------- ids in upper or mixed case


MIGRATED = """
name: Press P40
datapoints:
  - {id: SET_ACT_POSITION, name: SET_ACT_POSITION, address: "DB{db}.DBD0", data_type: REAL}
  - {id: rChamberTemp1, name: rChamberTemp1, address: "DB{db}.DBD4", data_type: REAL}
  - {name: Cycle count, address: "DB{db}.DBD8", data_type: DINT}
"""


async def test_a_type_document_may_give_ids_in_upper_or_mixed_case():
    fake, _, _, h = make()
    response = check(await h["put_type"](document=MIGRATED))
    assert response["status"] == "applied", response
    assert response["datapoints"]["added"] == ["SET_ACT_POSITION", "cycle_count",
                                               "rChamberTemp1"]
    assert response["generated_ids"] == {"Cycle count": "cycle_count"}   # made: lower case
    tid = response["asset_type_id"]
    got = check(await h["get_type"](asset_type_id=tid))
    assert check(await h["put_type"](document=got["yaml"]))["status"] == "no_change"
    # an id that differs from one of the type only in case is refused ...
    doc = yaml.safe_load(got["yaml"])
    doc["datapoints"].append({"id": "set_act_position", "name": "again", "address": "DB1.DBD9"})
    refused = check(await h["put_type"](document=doc, dry_run=True))
    assert refused["code"] == "invalid_value" and "only in case" in refused["problems"][0]
    # ... and so is a shape other than letters, digits and underscores
    doc["datapoints"][-1]["id"] = "SET.ACT"
    refused = check(await h["put_type"](document=doc, dry_run=True))
    assert re.search(r"a new id must match", refused["problems"][0])
    # an asset's own datapoint may be given in mixed case as well
    plc = seed_connection(fake)
    aid = await _asset(h, "Press A", plc, tid, 1, datapoints=[
        {"id": "xAxisLoad", "name": "X axis load", "address": "DB1.DBD30",
         "data_type": "REAL"}])
    own = check(await h["get_asset"](asset_id=aid))["own_datapoints"]
    assert [e["id"] for e in own] == ["xAxisLoad"]


async def test_a_type_id_never_differs_only_in_case_from_an_assets_own_row():
    fake, _, _, h = make()
    plc = seed_connection(fake)
    # a migrated machine: untyped, its own rows under the old tag names
    aid = str(uuid.uuid4())
    seed(fake, "asset_instances", asset_id=aid, name="Old press", connection_id=plc,
         deleted=False, configured_by="migration")
    for tag in ("SET_ACT_POSITION", "rChamberTemp1"):
        seed(fake, "asset_datapoints", asset_id=aid, datapoint_id=tag, name=tag,
             address="DB1.DBD0", data_type="REAL", deleted=False, configured_by="migration")
    # a type whose id differs from the machine's only in case cannot be set on it
    tid = await new_type(h, MIGRATED.replace("rChamberTemp1", "RCHAMBERTEMP1")
                         .replace("Press P40", "Press P41"))
    refused = check(await h["update_asset"](asset_id=aid, changes={
        "asset_type_id": tid, "address_params": {"db": 1}}, dry_run=True))
    assert refused["code"] == "invalid_value"
    assert "'RCHAMBERTEMP1'" in refused["problems"][0] and "'rChamberTemp1'" in \
        refused["problems"][0]
    # with the machine's ids exactly as stored it gets the type
    tid = await new_type(h, MIGRATED)
    applied = check(await h["update_asset"](asset_id=aid, changes={
        "asset_type_id": tid, "address_params": {"db": 1}}))
    assert applied["status"] == "applied", applied
    # a datapoint only this machine has, under an old tag name
    seed(fake, "asset_datapoints", asset_id=aid, datapoint_id="PV_B1", name="PV_B1",
         address="DB1.DBW20", data_type="INT", deleted=False, configured_by="migration")
    # a lower-case type id that differs from it only in case was accepted by
    # 3.0: still accepted, with a warning naming the id to use
    got = check(await h["get_type"](asset_type_id=tid))
    doc = yaml.safe_load(got["yaml"])
    doc["datapoints"].append({"id": "pv_b1", "name": "PV B1", "address": "DB{db}.DBW20"})
    warned = check(await h["put_type"](document=doc, dry_run=True))
    assert warned["status"] == "dry_run", warned
    assert any("differs only in case" in w and "give the type the id 'PV_B1'" in w
               for w in warned["warnings"]), warned["warnings"]
    # in upper or mixed case (new in 3.1) it is refused, naming the asset
    doc["datapoints"][-1]["id"] = "Pv_B1"
    refused = check(await h["put_type"](document=doc, dry_run=True))
    assert refused["code"] == "invalid_value" and "'Old press'" in refused["problems"][0]
    assert refused["affected_count"] == 1
    # the same id as the machine's: its own row lies over the type's datapoint
    doc["datapoints"][-1]["id"] = "PV_B1"
    applied = check(await h["put_type"](document=doc))
    assert applied["status"] == "applied" and not applied.get("warnings"), applied
    (reach,) = applied["affected_assets"]
    assert reach["datapoints"]["added"] == ["PV_B1"]
