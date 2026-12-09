"""The datapoints an asset collects from its type are judged by the app's
hook, with the asset's connection and address parameters, whenever a call
changes the combination of type, connection and parameters -- and only what
the call breaks is refused."""

import re
import uuid

from test_asset_model import DEVICE_KEY, check, make, new_type, seed, seed_connection

S7_TYPE = """
name: Press
datapoints:
  - {name: State, address: "DB{db}.DBW0", data_type: INT}
  - {name: Count, address: "DB{db}.DBD2", data_type: DINT}
"""


def driver_hook(calls=None):
    """A hook like the Industrial Collector's: on an asset, the address as
    the gateway reads it must fit the connection's driver."""
    def validate_datapoint(datapoint, context):
        if calls is not None:
            calls.append(dict(context))
        if context["level"] != "asset" or not context["driver"]:
            return datapoint, []
        address = (context["resolved"] or {}).get("address")
        if not address:
            return datapoint, []
        rule = {"s7": r"DB\d+\.DB[XBWD]\d+(\.\d)?",
                "modbus": r"(holding|input|coil):\d+"}[context["driver"]]
        if not re.fullmatch(rule, address):
            return None, [f"{address!r} is not a {context['driver']} address"]
        return datapoint, []
    return validate_datapoint


def modbus_connection(fake, name="Meter line"):
    cid = str(uuid.uuid4())
    seed(fake, "connections", connection_id=cid, name=name, gateway_id=DEVICE_KEY,
         driver="modbus", host="10.0.0.2", enabled=True, deleted=False,
         configured_by="board")
    return cid


async def test_creating_an_asset_judges_the_types_datapoints_with_its_driver():
    calls = []
    fake, _, _, h = make(validate_datapoint=driver_hook(calls))
    tid = await new_type(h, S7_TYPE)
    s7, modbus = seed_connection(fake), modbus_connection(fake)
    response = check(await h["create_asset"](fields={
        "name": "Press 1", "connection_id": modbus, "asset_type_id": tid,
        "address_params": {"db": 5}}))
    assert response["code"] == "validation_error"
    assert response["problems"] == [
        "datapoint count on asset 'Press 1': 'DB5.DBD2' is not a modbus address",
        "datapoint state on asset 'Press 1': 'DB5.DBW0' is not a modbus address"]
    assert response["failing_assets"][0]["datapoints"] == ["count", "state"]
    assert fake.payloads[-1][0] != "asset_instances"
    inherited = [c for c in calls if c["inherited"]]
    assert {c["datapoint_id"] for c in inherited} == {"state", "count"}
    assert inherited[0]["merged"]["address"].startswith("DB{db}")
    response = check(await h["create_asset"](fields={
        "name": "Press 1", "connection_id": s7, "asset_type_id": tid,
        "address_params": {"db": 5}}))
    assert response["status"] == "applied", response


async def test_an_own_row_over_the_types_datapoint_is_what_is_judged():
    fake, _, _, h = make(validate_datapoint=driver_hook())
    tid = await new_type(h, S7_TYPE)
    modbus = modbus_connection(fake)
    response = check(await h["create_asset"](
        fields={"name": "Press 1", "connection_id": modbus, "asset_type_id": tid,
                "address_params": {"db": 5}},
        datapoints=[{"id": "state", "address": "holding:0"},
                    {"id": "count", "address": "holding:2"}]))
    assert response["status"] == "applied", response


async def test_create_with_connection_checks_the_new_connection():
    fake, _, _, h = make(validate_datapoint=driver_hook())
    tid = await new_type(h, S7_TYPE)
    response = check(await h["create_asset_with_connection"](
        connection={"name": "Meter line", "driver": "modbus"},
        asset={"asset_type_id": tid, "address_params": {"db": 1}}))
    assert response["code"] == "validation_error" and response["part"] == "asset"
    assert fake.rows("connections") == []


async def test_moving_an_asset_or_changing_its_type_or_parameters():
    fake, _, _, h = make(validate_datapoint=driver_hook())
    s7_type = await new_type(h, S7_TYPE)
    modbus_type = await new_type(h, "name: Meter\ndatapoints:\n"
                                    "  - {name: State, address: 'holding:{base}'}\n")
    s7, modbus = seed_connection(fake), modbus_connection(fake)
    aid = check(await h["create_asset"](fields={
        "name": "Press 1", "connection_id": s7, "asset_type_id": s7_type,
        "address_params": {"db": 5}}))["asset_id"]
    # another connection
    response = check(await h["update_asset"](asset_id=aid, changes={"connection_id": modbus}))
    assert response["code"] == "validation_error"
    assert "on asset 'Press 1'" in response["problems"][0]
    # another type that fits the new connection, in the same call
    response = check(await h["update_asset"](asset_id=aid, changes={
        "connection_id": modbus, "asset_type_id": modbus_type, "address_params": {"base": 7}}))
    assert response["status"] == "applied", response
    # another type that does not fit
    response = check(await h["update_asset"](asset_id=aid, changes={
        "asset_type_id": s7_type, "address_params": {"db": 1}}))
    assert response["code"] == "validation_error", response
    # parameters: a value that makes the address invalid
    response = check(await h["update_asset"](asset_id=aid,
                                             changes={"address_params": {"base": "x"}}))
    assert response["code"] == "validation_error"
    assert "'holding:x'" in response["problems"][0]
    # a change that touches none of the three is not judged
    response = check(await h["update_asset"](asset_id=aid, changes={"description": "new"}))
    assert response["status"] == "applied"


async def test_changing_a_connections_driver_judges_every_asset_on_it():
    calls = []
    fake, _, _, h = make(validate_datapoint=driver_hook(calls))
    tid = await new_type(h, S7_TYPE)
    s7 = seed_connection(fake)
    for n in (1, 2):
        assert check(await h["create_asset"](fields={
            "name": f"Press {n}", "connection_id": s7, "asset_type_id": tid,
            "address_params": {"db": n}}))["ok"]
    response = check(await h["update_connection"](connection_id=s7,
                                                  changes={"driver": "modbus"}))
    assert response["code"] == "validation_error"
    assert len(response["failing_assets"]) == 2
    assert "(it fails on 1 more asset(s) too: 'Press 2')" in response["problems"][0]
    # a column the core owns does not call the hook
    before = len(calls)
    response = check(await h["update_connection"](connection_id=s7,
                                                  changes={"collect_interval": 30}))
    assert response["status"] == "applied" and len(calls) == before
    # an app column that changes nothing the hook objects to passes
    response = check(await h["update_connection"](connection_id=s7,
                                                  changes={"host": "10.0.0.9"}))
    assert response["status"] == "applied"


async def test_a_type_change_that_breaks_forty_assets_reads_as_one_answer():
    fake, _, _, h = make(validate_datapoint=driver_hook())
    tid = await new_type(h, S7_TYPE)
    s7 = seed_connection(fake)
    for n in range(40):
        seed(fake, "asset_instances", asset_id=str(uuid.uuid4()), name=f"Press {n:02d}",
             connection_id=s7, asset_type_id=tid, address_params={"db": n}, deleted=False)
    got = check(await h["get_type"](asset_type_id=tid))
    fake.calls.clear()
    broken = got["yaml"].replace("DB{db}.DBW0", "holding:0")
    response = check(await h["put_type"](document=broken, dry_run=True))
    assert response["code"] == "validation_error"
    assert response["problems"] == [
        "datapoint state on asset 'Press 00': 'holding:0' is not a s7 address (it fails "
        "on 39 more asset(s) too: 'Press 01', 'Press 02', 'Press 03', 'Press 04', "
        "'Press 05' and 34 more)"]
    assert len(response["failing_assets"]) == 40
    assert "40 asset(s)" in response["hint"]
    # bounded reads: the 40 assets' own rows in one read, not 40
    reads = [t for m, t in fake.calls if m == "getHistory"]
    assert reads.count("asset_datapoints") == 1
    assert len(reads) <= 8, reads
    # the unchanged datapoint is not judged again, the changed one passes
    fine = got["yaml"].replace("DB{db}.DBW0", "DB{db}.DBW10")
    response = check(await h["put_type"](document=fine))
    assert response["status"] == "applied", response


async def test_what_was_broken_before_never_blocks_a_type_change():
    fake, _, _, h = make(validate_datapoint=driver_hook())
    tid = await new_type(h, S7_TYPE)
    modbus = modbus_connection(fake)
    # an asset that is already broken (written before 2.3, or migrated)
    seed(fake, "asset_instances", asset_id="a1", name="Meter 1", connection_id=modbus,
         asset_type_id=tid, address_params={"db": 1}, deleted=False)
    got = check(await h["get_type"](asset_type_id=tid))
    # changing another column of the broken datapoint: a warning, not a refusal
    response = check(await h["put_type"](document=got["yaml"].replace(
        "data_type: INT", "data_type: INT\n  unit: pcs")))
    assert response["status"] == "applied", response
    assert any("failed the app's check before the type change and still do" in w
               for w in response["warnings"])
    # adding a datapoint that is broken for the asset: refused
    response = check(await h["put_type"](document=got["yaml"].replace(
        "datapoints:", "datapoints:\n- {name: Speed, address: 'DB{db}.DBD8'}")))
    assert response["code"] == "validation_error"
    assert response["problems"][0].startswith("datapoint speed on asset 'Meter 1'")


async def test_a_type_change_reaches_only_the_assets_of_that_type():
    calls = []
    fake, _, _, h = make(validate_datapoint=driver_hook(calls))
    press = await new_type(h, "name: Press\ndatapoints: [{name: State, address: 'DB1.DBW0'}]")
    other = await new_type(h, "name: Other\ndatapoints: [{name: State, address: 'DB1.DBW0'}]")
    s7 = seed_connection(fake)
    for name, tid in (("Press 1", press), ("Other 1", other)):
        assert check(await h["create_asset"](fields={
            "name": name, "connection_id": s7, "asset_type_id": tid}))["ok"]
    calls.clear()
    response = check(await h["put_type"](
        document="name: Press\ndatapoints: [{id: state, name: State, address: 'coil:1'}]",
        asset_type_id=press))
    assert response["code"] == "validation_error"
    assert [a["name"] for a in response["failing_assets"]] == ["Press 1"]
    assert {c["asset"]["name"] for c in calls if c["inherited"]} == {"Press 1"}


async def test_removing_an_own_row_that_covered_the_type_is_judged():
    fake, _, _, h = make(validate_datapoint=driver_hook())
    tid = await new_type(h, S7_TYPE)
    modbus = modbus_connection(fake)
    aid = check(await h["create_asset"](
        fields={"name": "Meter 1", "connection_id": modbus, "asset_type_id": tid,
                "address_params": {"db": 5}},
        datapoints=[{"id": "state", "address": "holding:0"},
                    {"id": "count", "address": "holding:2"}]))["asset_id"]
    response = check(await h["set_asset_datapoints"](
        asset_id=aid, datapoints=[{"id": "state", "deleted": True}]))
    assert response["code"] == "validation_error"
    assert response["problems"] == [
        "datapoint state on asset 'Meter 1': 'DB5.DBW0' is not a modbus address"]
    response = check(await h["set_asset_datapoints"](
        asset_id=aid, datapoints=[{"id": "count", "unit": "pcs"}]))
    assert response["status"] == "applied"


async def test_literal_braces_and_missing_parameters_in_the_context():
    calls = []
    fake, _, _, h = make(validate_datapoint=driver_hook(calls))
    tid = await new_type(h, "name: Raw\ndatapoints:\n"
                            "  - {name: Tag, address: 'DB1.DBX0.0', note: '{{x}} {n}'}\n")
    s7 = seed_connection(fake)
    response = check(await h["create_asset"](fields={
        "name": "Press 1", "connection_id": s7, "asset_type_id": tid,
        "address_params": {"n": 2}}))
    assert response["status"] == "applied", response
    context = [c for c in calls if c["inherited"]][-1]
    assert context["resolved"]["protocol"] == {"note": "{x} 2"}
    assert context["merged"]["protocol"] == {"note": "{{x}} {n}"}
    # without the parameter the asset is refused by the parameter rule; the
    # hook sees resolved None
    calls.clear()
    response = check(await h["create_asset"](fields={
        "name": "Press 2", "connection_id": s7, "asset_type_id": tid}))
    assert response["code"] == "validation_error" and "'n'" in response["problems"][0]


async def test_without_a_hook_nothing_more_is_read():
    fake, _, _, h = make()
    tid = await new_type(h, S7_TYPE)
    s7 = seed_connection(fake)
    for n in range(12):
        seed(fake, "asset_instances", asset_id=f"a{n}", name=f"Press {n}",
             connection_id=s7, asset_type_id=tid, address_params={"db": n}, deleted=False)
    got = check(await h["get_type"](asset_type_id=tid))
    fake.calls.clear()
    response = check(await h["put_type"](document=got["yaml"].replace("DBW0", "DBW4")))
    assert response["status"] == "applied"
    # put_type reads the assets' own rows for what the change reaches (3.1),
    # in one read of the table for 12 assets; nothing is judged
    assert fake.calls.count(("getHistory", "asset_datapoints")) == 1
    assert response["affected_count"] == 12
    assert all(a["breaks"] == [] and a["fails_already"] == []
               for a in response["affected_assets"])
    response = check(await h["update_connection"](connection_id=s7,
                                                  changes={"driver": "modbus"}))
    assert response["status"] == "applied"


async def test_an_asset_without_a_connection_is_not_judged():
    calls = []
    fake, _, _, h = make(validate_datapoint=driver_hook(calls))
    tid = await new_type(h, S7_TYPE)
    response = check(await h["create_asset"](fields={
        "name": "Group 1", "asset_type_id": tid, "address_params": {"db": 1}}))
    assert response["status"] == "applied"
    assert not [c for c in calls if c["inherited"]]
