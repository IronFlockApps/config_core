"""The asset-model tools (register_asset_model_tools): connections, asset
types as YAML documents, assets with their own datapoint rows.

Every response goes through json.dumps: serializability is part of the
contract. The fake implements the fleetdb carry-over merge, so ``latest``
shows what a gateway would read and ``payloads`` what went over the wire.
"""

import json
import uuid

import pytest
import yaml

from config_core import (
    DATAPOINT_ID_PATTERN,
    MODEL_TOPICS,
    datapoint_id_from_name,
    register_asset_model_tools,
    write_preset_type,
)
from config_core.model import ModelConfig, model_handlers
from config_core.model_store import ModelStore
from config_core.store import now_iso

from _fakes import MODEL_KEYS, FakeIronflock

DEVICE_KEY = 471
OTHER_GATEWAY = 999
APP_COLUMNS = ("driver", "host", "port", "slave_id", "password")

PACKER = """
name: Carton packer P200
description: Packs cartons
defaults:
  word_order: little
datapoints:
  - name: State
    address: "DB{db}.DBW0"
    data_type: INT
    values: {0: stopped, 1: running, 2: idle, 3: fault, 4: glue heating up}
  - name: Carton count
    address: "DB{db}.DBD2"
    data_type: DINT
    unit: pcs
  - name: Glue temperature
    address: "DB{db}.DBD6"
    data_type: REAL
    unit: degC
    scale: 0.1
    word_order: big
"""


def make(fake=None, **cfg):
    fake = fake or FakeIronflock(device_key=DEVICE_KEY, identity_keys=MODEL_KEYS)
    cfg.setdefault("connection_columns", APP_COLUMNS)
    store = ModelStore(fake, DEVICE_KEY, verify_retry_delay=0)
    config = ModelConfig(**cfg)
    return fake, store, config, model_handlers(store, config)


def check(response):
    json.dumps(response)
    assert isinstance(response.get("ok"), bool)
    assert response.get("status")
    assert response.get("hint")
    return response


def writes(fake, table=None):
    return [p for t, p in fake.payloads if table is None or t == table]


def seed(fake, table, authid="user-9", **row):
    row.setdefault("tsp", now_iso())
    return fake.external_append(table, row, authid=authid)


def seed_connection(fake, name="PLC 1", gateway_id=DEVICE_KEY, **columns):
    cid = columns.pop("connection_id", str(uuid.uuid4()))
    seed(fake, "connections", connection_id=cid, name=name, gateway_id=gateway_id,
         driver="s7", host="10.0.0.1", enabled=True, deleted=False,
         configured_by="board", **columns)
    return cid


async def put(handlers, document=PACKER, **kwargs):
    return check(await handlers["put_type"](document=document, **kwargs))


async def new_type(handlers, document=PACKER):
    response = await put(handlers, document)
    assert response["ok"] is True, response
    return response["asset_type_id"]


# ------------------------------------------------------------ datapoint ids


@pytest.mark.parametrize("name, expected", [
    ("Glue temperature", "glue_temperature"),
    ("GlueTemp", "glue_temp"),
    ("PLCState", "plc_state"),
    ("Drücke [bar]", "druecke_bar"),
    ("Température été", "temperature_ete"),
    ("  --  ", "datapoint"),
    ("DB10.DBW0", "db10_dbw0"),
])
def test_datapoint_id_rule(name, expected):
    import re
    assert datapoint_id_from_name(name) == expected
    assert re.fullmatch(DATAPOINT_ID_PATTERN, expected)


def test_datapoint_id_is_unique_and_short():
    assert datapoint_id_from_name("Speed", {"speed"}) == "speed_2"
    assert datapoint_id_from_name("Speed", {"speed", "speed_2"}) == "speed_3"
    long_id = datapoint_id_from_name("x" * 200)
    assert len(long_id) == 48


# ------------------------------------------------------------ connections


async def test_create_connection_generates_id_and_stamps():
    fake, _, _, h = make()
    response = check(await h["create_connection"](
        fields={"name": "Press line", "driver": "s7", "host": "10.0.0.5"}))
    assert response["status"] == "applied" and response["verified"] is True
    cid = response["connection_id"]
    assert str(uuid.UUID(cid)) == cid
    row = fake.latest("connections", connection_id=cid)
    assert row["gateway_id"] == DEVICE_KEY
    assert row["configured_by"] == "agent" and row["deleted"] is False
    assert row["collect_interval"] == 5 and row["enabled"] is True
    assert row["demo_mode"] is False
    assert any(r["level"] == "info" for r in fake.reported)


async def test_create_connection_dry_run_writes_nothing():
    fake, _, _, h = make()
    response = check(await h["create_connection"](
        fields={"name": "Press line", "driver": "s7"}, dry_run=True))
    assert response["status"] == "dry_run"
    assert response["would_write"]["name"] == "Press line"
    assert fake.payloads == [] and fake.reported == []


async def test_create_connection_with_given_id():
    fake, _, _, h = make()
    cid = str(uuid.uuid4())
    response = check(await h["create_connection"](
        fields={"name": "Press line"}, connection_id=cid.upper()))
    assert response["connection_id"] == cid
    response = check(await h["create_connection"](
        fields={"name": "Other"}, connection_id="my-plc"))
    assert response["ok"] is False and response["code"] == "invalid_value"
    response = check(await h["create_connection"](
        fields={"name": "Third"}, connection_id=cid))
    assert response["code"] == "already_exists"


async def test_configured_by_board_and_agent():
    fake, _, _, h = make()
    response = check(await h["create_connection"](
        fields={"name": "From board"}, configured_by="board"))
    row = fake.latest("connections", connection_id=response["connection_id"])
    assert row["configured_by"] == "board"
    assert fake.reported == []  # a board caller gets the response, no toast
    response = check(await h["create_connection"](
        fields={"name": "Forged"}, configured_by="migration"))
    assert response["code"] == "invalid_value"


async def test_connection_columns_are_declared():
    fake, _, _, h = make()
    response = check(await h["create_connection"](
        fields={"name": "Press line", "hots": "10.0.0.5"}))
    assert response["code"] == "invalid_value"
    assert "did you mean 'host'" in response["problems"][0]
    response = check(await h["create_connection"](
        fields={"name": "Press line", "password": "hunter2"}))
    assert response["code"] == "secret_rejected"
    response = check(await h["create_connection"](
        fields={"name": "Press line", "gateway_id": OTHER_GATEWAY}))
    assert response["code"] == "protected_column"
    response = check(await h["create_connection"](
        fields={"name": "Press line", "enabled": "maybe"}))
    assert response["code"] == "invalid_value"
    assert fake.payloads == []


async def test_connection_names_unique_per_gateway():
    fake, _, _, h = make()
    seed_connection(fake, "PLC 1")
    seed_connection(fake, "PLC 2", gateway_id=OTHER_GATEWAY)
    response = check(await h["create_connection"](fields={"name": "PLC 1"}))
    assert response["code"] == "already_exists"
    response = check(await h["create_connection"](fields={"name": "PLC 2"}))
    assert response["ok"] is True
    assert any("gateway 999" in w for w in response["warnings"])
    response = check(await h["create_connection"](fields={"name": "x"}))
    assert response["code"] == "invalid_name"


async def test_connection_hook_is_called_and_rejects():
    calls = []

    def validate(config, existing):
        calls.append((dict(config), existing))
        if config.get("driver") not in ("s7", "modbus-tcp"):
            return None, [f"driver {config.get('driver')!r} is not supported"]
        return {**config, "port": config.get("port") or 102}, []

    fake, _, _, h = make(validate_connection=validate)
    response = check(await h["create_connection"](
        fields={"name": "Press line", "driver": "foo"}))
    assert response["code"] == "validation_error"
    assert response["problems"] == ["driver 'foo' is not supported"]
    assert fake.payloads == []
    response = check(await h["create_connection"](
        fields={"name": "Press line", "driver": "s7"}))
    assert response["ok"] is True
    assert calls[-1][1] is None and calls[-1][0]["gateway_id"] == DEVICE_KEY
    row = fake.latest("connections", connection_id=response["connection_id"])
    assert row["port"] == 102


async def test_update_connection_writes_the_diff():
    fake, _, _, h = make()
    cid = seed_connection(fake, "PLC 1", port=102)
    response = check(await h["update_connection"](
        connection_id=cid, changes={"host": "10.0.0.9", "port": "102"}))
    assert response["status"] == "applied"
    assert set(response["changed_fields"]) == {"host"}
    payload = writes(fake, "connections")[-1]
    assert set(payload) == {"host", "connection_id", "deleted", "configured_by", "tsp"}
    response = check(await h["update_connection"](
        connection_id=cid, changes={"host": "10.0.0.9"}))
    assert response["status"] == "no_change"
    # by name instead of id
    response = check(await h["update_connection"](
        connection_id="PLC 1", changes={"collect_interval": 10}, dry_run=True))
    assert response["status"] == "dry_run"
    assert len(writes(fake)) == 1


async def test_update_connection_of_another_gateway_is_refused():
    fake, _, _, h = make()
    cid = seed_connection(fake, "PLC 9", gateway_id=OTHER_GATEWAY)
    response = check(await h["update_connection"](
        connection_id=cid, changes={"host": "x"}))
    assert response["code"] == "other_gateway"


async def test_update_connection_expected_tsp_conflict():
    fake, _, _, h = make()
    cid = seed_connection(fake, "PLC 1")
    response = check(await h["update_connection"](
        connection_id=cid, changes={"host": "x"}, expected_tsp="2020-01-01T00:00:00Z"))
    assert response["status"] == "conflict"


async def test_delete_connection_refused_while_assets_use_it():
    fake, _, _, h = make()
    cid = seed_connection(fake, "PLC 1")
    seed(fake, "asset_instances", asset_id=str(uuid.uuid4()), name="Packer 1",
         connection_id=cid, deleted=False)
    response = check(await h["delete_connection"](connection_id=cid))
    assert response["code"] == "in_use"
    assert "Packer 1" in response["problems"][0]
    assert fake.payloads == []


async def test_delete_connection_clears_secrets():
    fake = FakeIronflock(device_key=DEVICE_KEY, identity_keys=MODEL_KEYS,
                         secret_columns={"connections": {"password"}})
    fake, _, _, h = make(fake, secret_columns=("password",))
    cid = seed_connection(fake, "PLC 1", password="hunter2")
    got = check(await h["get_connection"](connection_id=cid))
    assert got["connection"]["password"] == "(set)"
    # an echo of the masked secret is ignored and the stored one kept
    response = check(await h["update_connection"](
        connection_id=cid, changes={"password": "(set)", "host": "10.0.0.2"}))
    assert "password" in response["ignored"]
    assert fake.latest("connections", connection_id=cid)["password"] == "hunter2"
    response = check(await h["delete_connection"](connection_id=cid, dry_run=True))
    assert response["status"] == "dry_run"
    response = check(await h["delete_connection"](connection_id=cid))
    assert response["status"] == "deleted"
    row = fake.latest("connections", connection_id=cid)
    assert row["deleted"] is True and row["password"] is None
    response = check(await h["delete_connection"](connection_id=cid))
    assert response["status"] == "no_change"


async def test_list_and_get_connections():
    fake, _, _, h = make()
    cid = seed_connection(fake, "PLC 1")
    seed_connection(fake, "PLC 9", gateway_id=OTHER_GATEWAY)
    seed(fake, "asset_instances", asset_id="a1", name="Packer 1", connection_id=cid)
    seed(fake, "asset_status", asset_id="a1", connection_id=cid, status="online")
    response = check(await h["list_connections"]())
    assert [c["name"] for c in response["connections"]] == ["PLC 1"]
    assert response["connections"][0]["assets"][0]["name"] == "Packer 1"
    response = check(await h["list_connections"](all_gateways=True))
    assert response["count"] == 2
    response = check(await h["get_connection"](connection_id=cid))
    assert response["assets"][0]["status"] == "online"
    response = check(await h["get_connection"](connection_id="PLC 2"))
    assert response["code"] == "not_found" and "PLC 1" in response["suggestions"]


# ------------------------------------------------------------ types


async def test_put_type_from_yaml_with_defaults():
    fake, _, _, h = make()
    response = await put(h)
    assert response["status"] == "applied" and response["created"] is True
    tid = response["asset_type_id"]
    assert response["generated_ids"] == {
        "State": "state", "Carton count": "carton_count",
        "Glue temperature": "glue_temperature"}
    row = fake.latest("asset_types", asset_type_id=tid)
    assert row["name"] == "Carton packer P200" and row["configured_by"] == "agent"
    state = fake.latest("asset_type_datapoints", asset_type_id=tid, datapoint_id="state")
    assert state["protocol"] == {"word_order": "little"}      # from defaults
    assert state["values"]["4"] == "glue heating up"
    assert state["unit"] is None and state["deleted"] is False
    glue = fake.latest("asset_type_datapoints", asset_type_id=tid,
                       datapoint_id="glue_temperature")
    assert glue["protocol"] == {"word_order": "big"}           # its own wins
    assert glue["scale"] == 0.1 and glue["unit"] == "degC"


async def test_put_type_dry_run_writes_nothing():
    fake, _, _, h = make()
    response = await put(h, dry_run=True)
    assert response["status"] == "dry_run"
    assert len(response["would_write"]) == 4
    assert fake.payloads == []


async def test_type_yaml_round_trip_writes_nothing():
    fake, _, _, h = make()
    tid = await new_type(h)
    got = check(await h["get_type"](asset_type_id=tid))
    document = yaml.safe_load(got["yaml"])
    assert document["id"] == tid
    # glue_temperature sets word_order big, so no key is common to all
    assert "defaults" not in document
    assert {p["id"]: p.get("word_order") for p in document["datapoints"]} == {
        "carton_count": "little", "glue_temperature": "big", "state": "little"}
    before = len(fake.payloads)
    response = await put(h, got["yaml"])
    assert response["status"] == "no_change", response
    assert len(fake.payloads) == before


async def test_round_trip_of_rows_as_the_platform_returns_them():
    # numbers as text, JSON as text, demo_value as text: what a read gives
    fake, _, _, h = make()
    tid = str(uuid.uuid4())
    seed(fake, "asset_types", asset_type_id=tid, name="Pump", deleted=False,
         configured_by="board")
    seed(fake, "asset_type_datapoints", asset_type_id=tid, datapoint_id="Flow.Rate",
         name="Flow", scale="0.5", demo_value="true", demo_variance="0.1",
         values='{"0": "off"}', protocol='{"slave_id": "{unit}", "invert": true}',
         address="holding:{reg}", unit="", deleted=False, configured_by="board")
    seed(fake, "asset_type_datapoints", asset_type_id=tid, datapoint_id="pressure",
         name="Pressure", protocol='{"slave_id": "{unit}"}', address="holding:2",
         deleted=False, configured_by="board")
    got = check(await h["get_type"](asset_type_id=tid))
    document = yaml.safe_load(got["yaml"])
    assert document["defaults"] == {"slave_id": "{unit}"}
    flow = document["datapoints"][0]
    assert flow["id"] == "Flow.Rate" and flow["scale"] == 0.5
    assert flow["demo_value"] is True and flow["invert"] is True
    response = await put(h, got["yaml"])
    assert response["status"] == "no_change", response
    assert fake.payloads == []


async def test_put_type_replaces_the_datapoint_list():
    fake, _, _, h = make()
    tid = await new_type(h)
    document = yaml.safe_load(check(await h["get_type"](asset_type_id=tid))["yaml"])
    points = document["datapoints"]
    # rename keeps the id; drop carton_count; add one without id
    for entry in points:
        if entry["id"] == "glue_temperature":
            entry["name"] = "Glue temp"
    document["datapoints"] = [p for p in points if p["id"] != "carton_count"]
    document["datapoints"].append({"name": "Speed", "unit": "cartons/min",
                                   "address": "DB{db}.DBD10"})
    response = await put(h, document)
    assert response["datapoints"]["removed"] == ["carton_count"]
    assert response["datapoints"]["added"] == ["speed"]
    assert response["datapoints"]["changed"] == ["glue_temperature"]
    assert fake.latest("asset_type_datapoints", asset_type_id=tid,
                       datapoint_id="carton_count")["deleted"] is True
    glue = fake.latest("asset_type_datapoints", asset_type_id=tid,
                       datapoint_id="glue_temperature")
    assert glue["name"] == "Glue temp"


async def test_put_type_matches_an_entry_without_id_by_name():
    fake, _, _, h = make()
    tid = await new_type(h)
    document = yaml.safe_load(PACKER)
    document["id"] = tid
    response = await put(h, document)
    assert response["status"] == "no_change", response


async def test_type_names_and_documents_are_checked():
    fake, _, _, h = make()
    await new_type(h)
    response = await put(h)                   # same name, new id
    assert response["code"] == "already_exists"
    response = await put(h, "name: S7 thing\ndriver: s7\ndatapoints: []\n")
    assert response["code"] == "invalid_value" and "names no protocol" in response["problems"][0]
    response = await put(h, "name: Renamed only\n")
    assert response["code"] == "invalid_value" and "datapoints is required" in response["problems"][0]
    response = await put(h, "name: [unclosed\n")
    assert response["code"] == "invalid_value"
    response = await put(h, "name: T\ndatapoints:\n  - name: A\n    id: Bad Id\n")
    assert response["code"] == "invalid_value"
    response = await put(h, "name: T\ndatapoints:\n  - {name: A, change_detection: true}\n")
    assert response["code"] == "invalid_value"
    response = await put(h, "name: T\ndatapoints:\n  - {name: A, id: a}\n  - {name: B, id: a}\n")
    assert response["code"] == "invalid_value"
    response = await put(h, "name: T\ndatapoints:\n  - {name: A, address: 'DB{db.DBW0'}\n")
    assert response["code"] == "validation_error"


async def test_type_parent_cycle_is_refused():
    fake, _, _, h = make()
    base = await new_type(h, "name: Packer\ndatapoints: []\n")
    child = await new_type(h, f"name: Packer P200\nparent: {base}\ndatapoints: []\n")
    grandchild = await new_type(h, f"name: Packer P200 S\nparent: {child}\ndatapoints: []\n")
    response = await put(h, f"id: {base}\nname: Packer\nparent: {grandchild}\ndatapoints: []\n")
    assert response["code"] == "cycle"
    response = await put(h, f"id: {base}\nname: Packer\nparent: {base}\ndatapoints: []\n")
    assert response["code"] == "cycle"
    response = await put(h, f"name: Orphan\nparent: {uuid.uuid4()}\ndatapoints: []\n")
    assert response["code"] == "not_found"
    # by name works, and a derived type's new datapoint avoids the parent's ids
    await put(h, f"id: {base}\nname: Packer\ndatapoints: [{{name: Speed}}]\n")
    response = await put(h, "name: Packer P300\nparent: Packer\n"
                            "datapoints: [{name: Speed, unit: x}, {name: speed}]\n")
    assert response["ok"] is True
    assert sorted(response["datapoints"]["added"]) == ["speed", "speed_2"]


async def test_preset_types_are_read_only():
    fake = FakeIronflock(device_key=DEVICE_KEY, identity_keys=MODEL_KEYS)
    document = {"id": "packml.machine", "name": "PackML machine",
                "datapoints": [{"name": "State", "values": {"1": "Clearing"}}]}
    response = await write_preset_type(fake, document, preset="PackML",
                                       preset_version="3.0", device_key=DEVICE_KEY)
    assert response["status"] == "applied", response
    row = fake.latest("asset_types", asset_type_id="packml.machine")
    assert row["preset"] == "PackML" and row["configured_by"] == "preset"
    again = await write_preset_type(fake, document, preset="PackML",
                                    preset_version="3.0", device_key=DEVICE_KEY)
    assert again["status"] == "no_change"
    newer = await write_preset_type(fake, {**document, "datapoints": []},
                                    preset="PackML", preset_version="3.1",
                                    device_key=DEVICE_KEY)
    assert newer["datapoints"]["removed"] == ["state"]

    fake, _, _, h = make(fake)
    got = check(await h["get_type"](asset_type_id="packml.machine"))
    response = await put(h, got["yaml"])
    assert response["code"] == "preset"
    response = check(await h["delete_type"](asset_type_id="packml.machine"))
    assert response["code"] == "preset"
    response = await put(h, "name: Mine\npreset: PackML\ndatapoints: []\n")
    assert response["code"] == "preset"
    # deriving from a preset is how users change one
    response = await put(h, "name: My packer\nparent: packml.machine\ndatapoints: []\n")
    assert response["ok"] is True
    # the seam never overwrites a user's type
    user_id = response["asset_type_id"]
    response = await write_preset_type(fake, {"id": user_id, "name": "X", "datapoints": []},
                                       preset="P", preset_version="1",
                                       device_key=DEVICE_KEY)
    assert response["code"] == "preset"


async def test_delete_type_rules():
    fake, _, _, h = make()
    base = await new_type(h, "name: Base\ndatapoints: [{name: A}]\n")
    child = await new_type(h, f"name: Child\nparent: {base}\ndatapoints: []\n")
    response = check(await h["delete_type"](asset_type_id=base))
    assert response["code"] == "in_use" and "Child" in response["problems"][0]
    seed(fake, "asset_instances", asset_id="a1", name="Machine 1", asset_type_id=child)
    response = check(await h["delete_type"](asset_type_id=child))
    assert response["code"] == "in_use" and "Machine 1" in response["problems"][0]
    seed(fake, "asset_instances", asset_id="a1", name="Machine 1", asset_type_id=None)
    check(await h["delete_type"](asset_type_id=child))
    before = len(fake.payloads)
    response = check(await h["delete_type"](asset_type_id=base, dry_run=True))
    assert response["status"] == "dry_run" and len(fake.payloads) == before
    response = check(await h["delete_type"](asset_type_id=base))
    assert response["status"] == "deleted"
    assert fake.latest("asset_type_datapoints", asset_type_id=base,
                       datapoint_id="a")["deleted"] is True
    assert check(await h["list_types"]())["count"] == 0
    # previous_yaml undoes it
    response = await put(h, response["previous_yaml"])
    assert response["ok"] is True and response["asset_type_id"] == base


async def test_datapoint_hook_on_a_type_has_no_connection():
    seen = []

    def validate_datapoint(datapoint, context):
        seen.append(context)
        if (datapoint.get("protocol") or {}).get("word_order") not in (None, "big", "little"):
            return None, ["word_order must be big or little"]
        return datapoint, []

    fake, _, _, h = make(validate_datapoint=validate_datapoint)
    response = await put(h, "name: T\ndatapoints: [{name: A, word_order: middle}]\n")
    assert response["code"] == "validation_error"
    assert response["problems"] == ["datapoint a: word_order must be big or little"]
    assert seen[-1]["level"] == "type" and seen[-1]["driver"] is None
    assert seen[-1]["connection"] is None
    assert fake.payloads == []


# ------------------------------------------------------------ assets


async def test_create_asset_on_a_connection_with_a_type():
    fake, _, _, h = make()
    cid = seed_connection(fake)
    tid = await new_type(h)
    response = check(await h["create_asset"](fields={
        "name": "Packer 1", "connection_id": cid, "asset_type_id": tid}))
    assert response["code"] == "validation_error"
    assert "'db'" in " ".join(response["problems"])
    response = check(await h["create_asset"](fields={
        "name": "Packer 1", "connection_id": cid, "asset_type_id": "Carton packer P200",
        "address_params": {"db": 11}}))
    assert response["status"] == "applied", response
    row = fake.latest("asset_instances", asset_id=response["asset_id"])
    assert row["asset_type_id"] == tid and row["connection_id"] == cid
    assert row["address_params"] == {"db": 11} and row["enabled"] is True
    assert row["configured_by"] == "agent" and row["parent_asset_id"] is None


async def test_asset_references_must_exist():
    fake, _, _, h = make()
    response = check(await h["create_asset"](fields={
        "name": "Packer 1", "connection_id": str(uuid.uuid4())}))
    assert response["code"] == "not_found"
    response = check(await h["create_asset"](fields={
        "name": "Packer 1", "asset_type_id": str(uuid.uuid4())}))
    assert response["code"] == "not_found"
    other = seed_connection(fake, "PLC 9", gateway_id=OTHER_GATEWAY)
    response = check(await h["create_asset"](fields={
        "name": "Packer 1", "connection_id": other}))
    assert response["code"] == "other_gateway"
    response = check(await h["create_asset"](fields={
        "name": "Packer 1", "address_params": {"DB": 1}}))
    assert response["code"] == "invalid_value"
    response = check(await h["create_asset"](fields={"name": "Packer 1", "colour": 1}))
    assert response["code"] == "invalid_value"
    assert fake.payloads == []


async def test_asset_names_are_unique_among_live_assets():
    fake, _, _, h = make()
    seed(fake, "asset_instances", asset_id="a1", name="Packer 1", deleted=False)
    seed(fake, "asset_instances", asset_id="a2", name="Old one", deleted=True)
    response = check(await h["create_asset"](fields={"name": "Packer 1"}))
    assert response["code"] == "already_exists"
    response = check(await h["create_asset"](fields={"name": "Old one"}))
    assert response["ok"] is True
    response = check(await h["update_asset"](asset_id="a1", changes={"name": "Old one"}))
    assert response["code"] == "already_exists"
    response = check(await h["create_asset"](fields={"name": "packer 1"}))
    assert any("similarly named" in w for w in response["warnings"])


async def test_asset_own_datapoints_ids_and_deviations():
    seen = []

    def validate_datapoint(datapoint, context):
        seen.append(context)
        return datapoint, []

    fake, _, _, h = make(validate_datapoint=validate_datapoint)
    cid = seed_connection(fake)
    tid = await new_type(h)
    response = check(await h["create_asset"](
        fields={"name": "Packer 2", "connection_id": cid, "asset_type_id": tid,
                "address_params": {"db": 12}},
        datapoints=[
            {"name": "Glue temperature", "address": "DB99.DBD6"},   # deviation by name
            {"name": "Line speed", "address": "DB12.DBD20", "data_type": "REAL",
             "change_detection": True},                              # its own
        ]))
    assert response["status"] == "applied", response
    assert response["datapoints"]["added"] == ["glue_temperature", "line_speed"]
    aid = response["asset_id"]
    glue = fake.latest("asset_datapoints", asset_id=aid, datapoint_id="glue_temperature")
    assert glue["address"] == "DB99.DBD6" and glue["name"] == "Glue temperature"
    assert glue["unit"] is None              # as the type says
    speed = fake.latest("asset_datapoints", asset_id=aid, datapoint_id="line_speed")
    assert speed["change_detection"] is True
    context = next(c for c in seen if c["datapoint_id"] == "line_speed")
    assert context["level"] == "asset" and context["driver"] == "s7"
    assert context["merged"]["data_type"] in ("REAL",)
    assert context["inherited"] is False
    # the type's datapoints the asset does not override are judged too
    inherited = {c["datapoint_id"]: c for c in seen if c.get("inherited")}
    assert set(inherited) == {"state", "carton_count"}
    assert inherited["state"]["resolved"]["address"] == "DB12.DBW0"


async def test_missing_address_parameter_in_own_rows():
    fake, _, _, h = make()
    response = check(await h["create_asset"](
        fields={"name": "Meter 1"},
        datapoints=[{"name": "Power", "address": "holding:{base}"}]))
    assert response["code"] == "validation_error"
    assert "'base'" in response["problems"][0]


async def test_asset_hook_rejection_reaches_the_caller():
    def validate_datapoint(datapoint, context):
        if context["driver"] == "s7" and not str(datapoint.get("address") or "").startswith("DB"):
            return None, [f"{datapoint.get('address')!r} is not an S7 address"]
        return datapoint, []

    fake, _, _, h = make(validate_datapoint=validate_datapoint)
    cid = seed_connection(fake)
    response = check(await h["create_asset"](
        fields={"name": "Machine 1", "connection_id": cid},
        datapoints=[{"name": "T", "address": "holding:1"}]))
    assert response["code"] == "validation_error"
    assert response["problems"] == ["datapoint t: 'holding:1' is not an S7 address"]
    assert fake.payloads == []


async def test_asset_parent_cycle_and_foreign_parents():
    fake, _, _, h = make()
    a = check(await h["create_asset"](fields={"name": "Line A"}))["asset_id"]
    b = check(await h["create_asset"](fields={"name": "Cell B", "parent_asset_id": a}))["asset_id"]
    c = check(await h["create_asset"](fields={"name": "Unit C", "parent_asset_id": "Cell B"}))
    assert fake.latest("asset_instances", asset_id=c["asset_id"])["parent_asset_id"] == b
    response = check(await h["update_asset"](asset_id=a, changes={"parent_asset_id": c["asset_id"]}))
    assert response["code"] == "cycle"
    response = check(await h["update_asset"](asset_id=a, changes={"parent_asset_id": a}))
    assert response["code"] == "cycle"
    foreign = str(uuid.uuid4())
    response = check(await h["create_asset"](fields={"name": "Part X1", "parent_asset_id": foreign}))
    assert response["code"] == "not_found"
    fake2, _, _, h2 = make(foreign_parents=True)
    response = check(await h2["create_asset"](fields={"name": "Part X1", "parent_asset_id": foreign}))
    assert response["ok"] is True and "another collector" in response["warnings"][0]


async def test_update_asset_checks_params_when_the_type_changes():
    fake, _, _, h = make()
    cid = seed_connection(fake)
    tid = await new_type(h)
    aid = check(await h["create_asset"](fields={"name": "Machine 1", "connection_id": cid}))["asset_id"]
    response = check(await h["update_asset"](asset_id=aid, changes={"asset_type_id": tid}))
    assert response["code"] == "validation_error"
    response = check(await h["update_asset"](
        asset_id=aid, changes={"asset_type_id": tid, "address_params": {"db": 3}}))
    assert response["status"] == "applied"
    assert set(response["changed_fields"]) == {"asset_type_id", "address_params"}
    payload = writes(fake, "asset_instances")[-1]
    assert set(payload) == {"asset_type_id", "address_params", "asset_id", "deleted",
                            "configured_by", "tsp"}
    response = check(await h["update_asset"](asset_id=aid, changes={"address_params": {"db": 3}}))
    assert response["status"] == "no_change"


async def test_assets_on_another_gateway_are_refused():
    fake, _, _, h = make()
    other = seed_connection(fake, "PLC 9", gateway_id=OTHER_GATEWAY)
    seed(fake, "asset_instances", asset_id="a9", name="Far", connection_id=other)
    for op, kwargs in (("update_asset", {"changes": {"description": "x"}}),
                       ("delete_asset", {}),
                       ("set_asset_datapoints", {"datapoints": [{"name": "A"}]})):
        response = check(await h[op](asset_id="a9", **kwargs))
        assert response["code"] == "other_gateway", op


async def test_set_asset_datapoints_partial_and_replace():
    fake, _, _, h = make()
    aid = check(await h["create_asset"](
        fields={"name": "Meter 1"},
        datapoints=[{"name": "Power", "address": "holding:1", "word_order": "big",
                     "byte_order": "big"},
                    {"name": "Energy", "address": "holding:3"}]))["asset_id"]
    before = len(fake.payloads)
    response = check(await h["set_asset_datapoints"](
        asset_id=aid, datapoints=[{"id": "power", "byte_order": None, "invert": False}],
        dry_run=True))
    assert response["status"] == "dry_run" and len(fake.payloads) == before
    response = check(await h["set_asset_datapoints"](
        asset_id=aid, datapoints=[{"id": "power", "byte_order": None, "invert": False}]))
    assert response["datapoints"]["changed"] == ["power"]
    power = fake.latest("asset_datapoints", asset_id=aid, datapoint_id="power")
    assert power["protocol"] == {"word_order": "big", "invert": False}
    assert power["address"] == "holding:1"
    payload = writes(fake, "asset_datapoints")[-1]
    assert set(payload) == {"protocol", "asset_id", "datapoint_id", "deleted",
                            "configured_by", "tsp"}
    response = check(await h["set_asset_datapoints"](
        asset_id=aid, datapoints="defaults: {word_order: little}\n"
                                 "datapoints:\n  - {id: power, name: Power, address: 'holding:1'}\n",
        replace=True))
    assert response["datapoints"]["removed"] == ["energy"]
    assert fake.latest("asset_datapoints", asset_id=aid, datapoint_id="energy")["deleted"] is True
    power = fake.latest("asset_datapoints", asset_id=aid, datapoint_id="power")
    assert power["protocol"] == {"word_order": "little"}
    response = check(await h["set_asset_datapoints"](
        asset_id=aid, datapoints=[{"id": "power", "deleted": True}]))
    assert response["datapoints"]["removed"] == ["power"]
    response = check(await h["set_asset_datapoints"](
        asset_id=aid, datapoints=[{"id": "brand_new"}]))
    assert response["code"] == "invalid_value"   # an asset-only datapoint needs a name


async def test_delete_asset_marks_its_rows_deleted():
    fake, _, _, h = make()
    parent = check(await h["create_asset"](fields={"name": "Line"}))["asset_id"]
    aid = check(await h["create_asset"](
        fields={"name": "Meter 1", "parent_asset_id": parent},
        datapoints=[{"name": "Power", "address": "holding:1"}]))["asset_id"]
    response = check(await h["delete_asset"](asset_id=parent))
    assert response["code"] == "in_use" and "Meter 1" in response["problems"][0]
    response = check(await h["delete_asset"](asset_id=aid, dry_run=True))
    assert response["status"] == "dry_run"
    assert fake.latest("asset_instances", asset_id=aid)["deleted"] is False
    response = check(await h["delete_asset"](asset_id=aid))
    assert response["status"] == "deleted"
    assert fake.latest("asset_instances", asset_id=aid)["deleted"] is True
    assert fake.latest("asset_datapoints", asset_id=aid, datapoint_id="power")["deleted"] is True
    assert response["previous_datapoints"][0]["id"] == "power"
    # 'previous' undoes it under the same id
    undo = check(await h["create_asset"](fields=response["previous"],
                                         datapoints=response["previous_datapoints"]))
    assert undo["status"] == "applied" and undo["asset_id"] == aid
    assert fake.latest("asset_datapoints", asset_id=aid, datapoint_id="power")["deleted"] is False
    check(await h["delete_asset"](asset_id=aid))
    # the name is free again
    assert check(await h["create_asset"](fields={"name": "Meter 1"}))["ok"] is True


async def test_get_asset_shows_rows_resolved_list_and_state():
    fake, _, _, h = make()
    cid = seed_connection(fake)
    tid = await new_type(h)
    aid = check(await h["create_asset"](fields={
        "name": "Packer 1", "connection_id": cid, "asset_type_id": tid,
        "address_params": {"db": 11}},
        datapoints=[{"id": "state", "values": {"5": "cleaning"}}]))["asset_id"]
    seed(fake, "resolved_datapoints", asset_id=aid, datapoint_id="state",
         address="DB11.DBW0", source="type", gateway_id=DEVICE_KEY, deleted=False)
    seed(fake, "asset_status", asset_id=aid, status="offline", detail="timeout",
         resolve_detail="", gateway_id=DEVICE_KEY)
    response = check(await h["get_asset"](asset_id="Packer 1"))
    assert response["asset"]["asset_id"] == aid
    assert response["connection"]["name"] == "PLC 1"
    assert response["asset_type"]["name"] == "Carton packer P200"
    assert response["own_datapoints"] == [{"id": "state", "values": {"5": "cleaning"}}]
    assert response["resolved_datapoints"][0]["address"] == "DB11.DBW0"
    assert response["live_status"]["status"] == "offline"
    assert "offline" in response["hint"]
    assert "checks" not in response
    listed = check(await h["list_assets"](asset_type_id=tid))
    assert listed["assets"][0]["type_name"] == "Carton packer P200"
    assert listed["assets"][0]["connection_name"] == "PLC 1"
    assert listed["assets"][0]["live_status"]["status"] == "offline"


# ------------------------------------------------------- connection + asset


async def test_create_asset_with_connection_in_one_call():
    fake, _, _, h = make()
    tid = await new_type(h)
    before = len(fake.payloads)
    args = dict(
        connection={"name": "Packer PLC", "driver": "s7", "host": "10.0.0.7"},
        asset={"asset_type_id": tid, "address_params": {"db": 11}},
        datapoints=[{"id": "state", "values": {"9": "service"}}],
    )
    response = check(await h["create_asset_with_connection"](**args, dry_run=True))
    assert response["status"] == "dry_run" and len(fake.payloads) == before
    response = check(await h["create_asset_with_connection"](**args))
    assert response["status"] == "applied" and response["verified"] is True
    connection = fake.latest("connections", connection_id=response["connection_id"])
    asset = fake.latest("asset_instances", asset_id=response["asset_id"])
    assert asset["connection_id"] == connection["connection_id"]
    assert asset["name"] == "Packer PLC"              # defaults to the connection's
    assert connection["gateway_id"] == DEVICE_KEY
    assert fake.latest("asset_datapoints", asset_id=asset["asset_id"],
                       datapoint_id="state")["values"] == {"9": "service"}
    tables = [t for t, _ in fake.payloads[before:]]
    assert tables == ["connections", "asset_instances", "asset_datapoints"]


async def test_create_asset_with_connection_validates_both_first():
    fake, _, _, h = make()
    seed(fake, "asset_instances", asset_id="a1", name="Taken")
    response = check(await h["create_asset_with_connection"](
        connection={"name": "New PLC", "driver": "s7"}, asset={"name": "Taken"}))
    assert response["code"] == "already_exists" and response["part"] == "asset"
    response = check(await h["create_asset_with_connection"](
        connection={"name": "x"}, asset={"name": "Fine"}))
    assert response["part"] == "connection"
    assert fake.payloads == []


async def test_a_failed_write_says_what_landed():
    fake, _, _, h = make()
    fake.fail_next("append_to_table", n=1)
    response = check(await h["create_connection"](fields={"name": "PLC 1"}))
    assert response["status"] == "failed" and response["code"] == "write_failed"
    assert response["written"] == []
    assert any(r["level"] == "warn" for r in fake.reported)


async def test_link_failure_is_reported():
    fake, _, _, h = make()
    fake.fail_next("getHistory")
    response = check(await h["list_assets"]())
    assert response["code"] == "link_error"


# ------------------------------------------------------------ registration


async def test_register_asset_model_tools_registers_every_topic():
    fake = FakeIronflock(device_key=DEVICE_KEY, identity_keys=MODEL_KEYS)
    failed = await register_asset_model_tools(
        fake, connection_columns=APP_COLUMNS, device_key=DEVICE_KEY)
    assert failed == []
    assert set(fake.registered) == set(MODEL_TOPICS.values())
    assert not set(MODEL_TOPICS.values()) & {"app_assets.list", "app_assets.create"}
    handler = fake.registered["app_asset_instances.create_with_connection"]
    response = check(await handler({"connection": {"name": "PLC 1", "driver": "s7"},
                                    "device_key": DEVICE_KEY}))
    assert response["status"] == "applied"
    response = check(await fake.registered["app_connections.list"]())
    assert response["count"] == 1
    response = check(await handler(bogus=1))
    assert response["code"] == "invalid_value"


async def test_register_rejects_a_hook_that_is_not_callable():
    fake = FakeIronflock(device_key=DEVICE_KEY)
    failed = await register_asset_model_tools(fake, validate_datapoint="nope",
                                              device_key=DEVICE_KEY)
    assert sorted(failed) == sorted(MODEL_TOPICS.values())
    assert fake.registered == {}
    failed = await register_asset_model_tools(
        fake, topics={"delete_asset": None, "delete_type": None}, device_key=DEVICE_KEY)
    assert failed == [] and "app_asset_instances.delete" not in fake.registered


async def test_a_raising_hook_rejects():
    def validate_connection(config, existing):
        raise ValueError("driver table not loaded")

    fake, _, _, h = make(validate_connection=validate_connection)
    response = check(await h["create_connection"](fields={"name": "PLC 1"}))
    assert response["code"] == "validation_error"
    assert response["problems"] == ["validation failed: driver table not loaded"]
    assert fake.payloads == []


async def test_documents_without_pyyaml_fall_back_to_json(monkeypatch):
    import sys
    from config_core import model_rows

    monkeypatch.setitem(sys.modules, "yaml", None)     # import yaml -> ImportError
    document, problem = model_rows.parse_document('{"name": "T", "datapoints": []}')
    assert problem is None and document["name"] == "T"
    document, problem = model_rows.parse_document("name: T\n")
    assert document is None and "PyYAML" in problem
    assert json.loads(model_rows.dump_document({"name": "T"})) == {"name": "T"}


async def test_the_readme_example_type():
    import re
    readme = open(__file__.replace("tests/test_asset_model.py", "README.md")).read()
    example = re.search(r"### Asset types as YAML.*?```yaml\n(.*?)```", readme, re.S).group(1)
    document = yaml.safe_load(example)
    fake, _, _, h = make()
    parent = await new_type(h, f"id: {document['parent']}\nname: Carton packer\ndatapoints: []\n")
    response = await put(h, example)
    assert response["status"] == "applied", response
    assert response["asset_type_id"] == document["id"]
    assert response["generated_ids"] == {"Glue temperature": "glue_temperature"}
    got = check(await h["get_type"](asset_type_id=document["id"]))
    assert got["parent"]["asset_type_id"] == parent
    assert yaml.safe_load(got["yaml"])["defaults"] == {"slave_id": "{unit}"}
    assert (await put(h, got["yaml"]))["status"] == "no_change"
    cid = seed_connection(fake)
    response = check(await h["create_asset"](fields={
        "name": "Packer 1", "connection_id": cid, "asset_type_id": document["id"],
        "address_params": {"db": 11}}))
    assert response["code"] == "validation_error"        # {unit} is missing
    response = check(await h["create_asset"](fields={
        "name": "Packer 1", "connection_id": cid, "asset_type_id": document["id"],
        "address_params": {"db": 11, "unit": 3}}))
    assert response["status"] == "applied"
