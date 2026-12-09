"""Rows the gateway's migration wrote (configured_by: migration) stay
readable and editable: old tag names as datapoint ids, names outside the
app's pattern, doubled braces, empty assets, missing optional columns."""

import json

import yaml

from config_core import write_preset_type
from test_asset_model import DEVICE_KEY, check, make, seed, writes

TAGS = ("SET_ACT_POSITION", "PRODUCT_BEARING_TYPE_C01", "Spannung_L1_N",
        "rChamberTemp1", "xAlmEmgStop", "PV_B1")


def migrated(fake):
    """An install as the migration leaves it."""
    def m(table, **row):
        return seed(fake, table, authid="device-471", configured_by="migration", **row)

    # two connections of one gateway on the same host, names off the pattern;
    # optional columns missing, numbers as the platform returns them (text)
    m("connections", connection_id="c1", name="PLC-1", gateway_id=DEVICE_KEY,
      driver="s7", host="10.0.0.5", collect_interval="5", deleted=False)
    m("connections", connection_id="c2", name="S7-1214C DB1", gateway_id=DEVICE_KEY,
      driver="s7", host="10.0.0.5", enabled=None, demo_mode=None)
    m("asset_instances", asset_id="a1", name="EXTRUDER SIM", connection_id="c1",
      asset_type_id=None, address_params=None, deleted=False)
    m("asset_instances", asset_id="a2", name="123", connection_id="c2")   # empty old spec
    m("asset_instances", asset_id="a3", name="ATFD-PLC", connection_id="c2",
      enabled=True, description=None)
    for n, tag in enumerate(TAGS):
        row = {"asset_id": "a1", "datapoint_id": tag, "name": tag,
               "address": f"DB1.DBD{n * 4}", "data_type": "REAL",
               "protocol": json.dumps({"interval": 2, "note": "{{raw}} {{db}}"}),
               "demo_value": "12.5", "demo_variance": "0.5", "deleted": False}
        if n % 2:
            row["change_detection"] = True
        if n == 5:
            row.pop("protocol")
            row["scale"] = "0.1"
            row["values"] = json.dumps({"0": "off", "1": "on"})
        m("asset_datapoints", **row)
    m("asset_datapoints", asset_id="a3", datapoint_id="xAlmEmgStop", name=None,
      address="DB2.DBX0.0")


async def test_get_and_list_work_on_migrated_rows():
    fake, _, _, h = make()
    migrated(fake)
    listed = check(await h["list_assets"]())
    assert [a["name"] for a in listed["assets"]] == ["123", "ATFD-PLC", "EXTRUDER SIM"]
    assert check(await h["list_connections"]())["count"] == 2
    got = check(await h["get_asset"](asset_id="EXTRUDER SIM"))
    assert [e["id"] for e in got["own_datapoints"]] == sorted(TAGS)
    entry = next(e for e in got["own_datapoints"] if e["id"] == "PV_B1")
    assert entry["scale"] == 0.1 and entry["values"] == {"0": "off", "1": "on"}
    assert "checks" not in got                    # doubled braces are no parameters
    got = check(await h["get_asset"](asset_id="123"))
    assert got["own_datapoints"] == [] and got["asset_type"] is None
    got = check(await h["get_connection"](connection_id="S7-1214C DB1"))
    assert {a["name"] for a in got["assets"]} == {"123", "ATFD-PLC"}


async def test_writing_back_what_get_returned_writes_nothing():
    fake, _, _, h = make()
    migrated(fake)
    got = check(await h["get_asset"](asset_id="a1"))
    for kwargs in ({}, {"replace": True}):
        response = check(await h["set_asset_datapoints"](
            asset_id="a1", datapoints=got["own_datapoints"], **kwargs))
        assert response["status"] == "no_change", response
        assert response["datapoints"]["unchanged"] == len(TAGS)
    as_yaml = yaml.safe_dump(got["own_datapoints"])
    response = check(await h["set_asset_datapoints"](asset_id="a1", datapoints=as_yaml))
    assert response["status"] == "no_change"
    got = check(await h["get_asset"](asset_id="a3"))
    response = check(await h["set_asset_datapoints"](asset_id="a3",
                                                      datapoints=got["own_datapoints"]))
    assert response["status"] == "no_change"
    assert fake.payloads == []


async def test_a_hook_that_dislikes_old_rows_does_not_block_an_unchanged_write_back():
    def validate_datapoint(datapoint, context):
        if "{{" in json.dumps(datapoint.get("protocol") or {}):
            return None, ["doubled braces"]
        return datapoint, []

    fake, _, _, h = make(validate_datapoint=validate_datapoint)
    migrated(fake)
    got = check(await h["get_asset"](asset_id="a1"))
    response = check(await h["set_asset_datapoints"](asset_id="a1",
                                                      datapoints=got["own_datapoints"]))
    assert response["status"] == "no_change"
    # the row that is written is judged
    response = check(await h["set_asset_datapoints"](
        asset_id="a1", datapoints=[{"id": "rChamberTemp1", "unit": "degC"}]))
    assert response["problems"] == ["datapoint rChamberTemp1: doubled braces"]


async def test_changing_one_entry_changes_only_that_row_and_keeps_every_id():
    fake, _, _, h = make()
    migrated(fake)
    got = check(await h["get_asset"](asset_id="a1"))
    entries = [dict(e) for e in got["own_datapoints"]]
    next(e for e in entries if e["id"] == "Spannung_L1_N")["unit"] = "V"
    response = check(await h["set_asset_datapoints"](asset_id="a1", datapoints=entries,
                                                      configured_by="board"))
    assert response["status"] == "applied", response
    assert response["datapoints"]["changed"] == ["Spannung_L1_N"]
    payloads = writes(fake, "asset_datapoints")
    assert payloads == [{"unit": "V", "asset_id": "a1", "datapoint_id": "Spannung_L1_N",
                         "deleted": False, "configured_by": "board",
                         "tsp": payloads[0]["tsp"]}]
    row = fake.latest("asset_datapoints", asset_id="a1", datapoint_id="Spannung_L1_N")
    assert row["protocol"] == json.dumps({"interval": 2, "note": "{{raw}} {{db}}"})
    ids = {r["datapoint_id"] for r in fake.rows("asset_datapoints") if r["asset_id"] == "a1"}
    assert ids == set(TAGS)
    # a single entry by its old id, by the assistant
    response = check(await h["set_asset_datapoints"](
        asset_id="a1", datapoints=[{"id": "SET_ACT_POSITION", "unit": "mm"}]))
    assert response["datapoints"]["changed"] == ["SET_ACT_POSITION"]
    assert writes(fake, "asset_datapoints")[-1]["configured_by"] == "agent"


async def test_a_new_datapoint_gets_an_id_that_cannot_be_confused_with_an_old_one():
    fake, _, _, h = make()
    migrated(fake)
    response = check(await h["set_asset_datapoints"](asset_id="a1", datapoints=[
        {"name": "PV B1", "address": "DB1.DBD100"},
        {"name": "Set act position", "address": "DB1.DBD104"}]))
    assert response["status"] == "applied", response
    assert response["datapoints"]["generated_ids"] == {
        "PV B1": "pv_b1_2", "Set act position": "set_act_position_2"}
    # an entry named exactly like an old datapoint is that datapoint
    response = check(await h["set_asset_datapoints"](
        asset_id="a1", datapoints=[{"name": "rChamberTemp1", "unit": "degC"}]))
    assert response["datapoints"]["changed"] == ["rChamberTemp1"]
    # an explicit id differing from an old one only in case is refused
    response = check(await h["set_asset_datapoints"](
        asset_id="a1", datapoints=[{"id": "pv_b1", "name": "Pressure"}]))
    assert response["code"] == "invalid_value" and "only in case" in response["problems"][0]


async def test_names_off_the_pattern_stay_valid_until_they_change():
    fake, _, _, h = make()                         # default pattern: no hyphens
    migrated(fake)
    got = check(await h["get_asset"](asset_id="ATFD-PLC"))
    # the board form sends the whole row back, name included
    changes = {**got["asset"], "description": "Filling line"}
    response = check(await h["update_asset"](asset_id="a3", changes=changes,
                                             expected_tsp=got["_meta"]["tsp"]))
    assert response["status"] == "applied", response
    assert set(response["changed_fields"]) == {"description"}
    assert writes(fake, "asset_instances")[-1]["configured_by"] == "agent"
    response = check(await h["update_asset"](asset_id="a3", changes={"name": "ATFD-PLC2"}))
    assert response["code"] == "invalid_name"
    response = check(await h["update_asset"](asset_id="a3", changes={"name": "ATFD PLC"}))
    assert response["status"] == "applied"
    response = check(await h["update_connection"](
        connection_id="c1", changes={"name": "PLC-1", "collect_interval": 10}))
    assert response["status"] == "applied", response
    assert set(response["changed_fields"]) == {"collect_interval"}
    response = check(await h["update_connection"](connection_id="c2",
                                                  changes={"host": "10.0.0.6"}))
    assert response["status"] == "applied", response
    response = check(await h["update_connection"](connection_id="c2",
                                                  changes={"name": "S7-1500"}))
    assert response["code"] == "invalid_name"
    # an echo of address_params as an object of a row that stores it as text
    seed(fake, "asset_instances", asset_id="a4", name="Press 4", address_params='{"db": 3}')
    response = check(await h["update_asset"](asset_id="a4",
                                             changes={"address_params": {"db": 3}}))
    assert response["status"] == "no_change"


async def test_delete_and_in_use_on_migrated_rows():
    fake, _, _, h = make()
    migrated(fake)
    response = check(await h["delete_connection"](connection_id="c2"))
    assert response["code"] == "in_use"
    assert {a["name"] for a in response["assets"]} == {"123", "ATFD-PLC"}
    response = check(await h["delete_asset"](asset_id="a1"))
    assert response["status"] == "deleted"
    assert {e["id"] for e in response["previous_datapoints"]} == set(TAGS)
    assert all(fake.latest("asset_datapoints", asset_id="a1", datapoint_id=t)["deleted"]
               for t in TAGS)
    assert writes(fake, "asset_instances")[-1]["configured_by"] == "agent"
    # undo: the old name and the old ids come back
    undo = check(await h["create_asset"](fields=response["previous"],
                                         datapoints=response["previous_datapoints"]))
    assert undo["status"] == "applied", undo
    assert undo["datapoints"]["added"] == sorted(TAGS)
    response = check(await h["delete_connection"](connection_id="c1"))
    assert response["code"] == "in_use"
    for aid in ("a1", "a2", "a3"):
        check(await h["delete_asset"](asset_id=aid))
    response = check(await h["delete_connection"](connection_id="c2"))
    assert response["status"] == "deleted"
    # reviving a deleted asset under its old name, off the pattern
    previous = fake.latest("asset_instances", asset_id="a3")
    response = check(await h["create_asset"](
        fields={"asset_id": "a3", "name": "ATFD-PLC"}))
    assert response["status"] == "applied", response
    assert previous["name"] == "ATFD-PLC"
    response = check(await h["create_asset"](fields={"name": "ATFD-PLC2"}))
    assert response["code"] == "invalid_name"


async def test_types_with_old_ids_round_trip_and_presets_keep_them():
    fake, _, _, h = make()
    seed(fake, "asset_types", asset_type_id="t-old", name="Old type", deleted=False,
         configured_by="migration")
    for tag in ("PV_B1", "xAlmEmgStop"):
        seed(fake, "asset_type_datapoints", asset_type_id="t-old", datapoint_id=tag,
             name=tag, address="DB1.DBX0.0", deleted=False, configured_by="migration")
    got = check(await h["get_type"](asset_type_id="t-old"))
    assert check(await h["put_type"](document=got["yaml"]))["status"] == "no_change"
    document = yaml.safe_load(got["yaml"])
    document["datapoints"].append({"name": "PV B1", "address": "DB1.DBX0.1"})
    response = check(await h["put_type"](document=document))
    assert response["generated_ids"] == {"PV B1": "pv_b1_2"}

    # a preset whose stored rows carry such ids: a new version keeps them
    seed(fake, "asset_types", asset_type_id="packml", name="PackML", preset="PackML",
         preset_version="1", deleted=False, configured_by="preset")
    seed(fake, "asset_type_datapoints", asset_type_id="packml", datapoint_id="UnitState",
         name="Unit state", deleted=False, configured_by="preset")
    preset = {"id": "packml", "name": "PackML",
              "datapoints": [{"id": "UnitState", "name": "Unit state"},
                             {"name": "Mode"}]}
    response = await write_preset_type(fake, preset, preset="PackML", preset_version="2",
                                       device_key=DEVICE_KEY)
    assert response["status"] == "applied", response
    assert response["datapoints"]["added"] == ["mode"]
    preset["datapoints"].append({"id": "New-Tag", "name": "New"})
    response = await write_preset_type(fake, preset, preset="PackML", preset_version="3",
                                       device_key=DEVICE_KEY)
    assert response["code"] == "invalid_value"      # a NEW id still follows the rule
