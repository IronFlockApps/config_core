"""A connection of another gateway, and the assets on it, are changed and
deleted through whichever gateway the call runs on.

A tool call runs on one gateway, and only on one that is online; the
connection's own gateway may not be. So the tools change the rows as a board
form does: the connection keeps its ``gateway_id``, its gateway applies the
change when it is online, and the response says so (``applies_elsewhere``:
who applies it, and what this call could not check for that gateway).
Creating a connection stays with the gateway the call runs on, and
``gateway_id`` itself is never changed by a tool.
"""

import json
import uuid

from _fakes import MODEL_KEYS, FakeIronflock
from test_asset_model import (
    DEVICE_KEY,
    OTHER_GATEWAY,
    check,
    make,
    new_type,
    seed,
    seed_connection,
    writes,
)
from test_inherited_validation import S7_TYPE, driver_hook

THIRD_GATEWAY = 555
SECRET = "hunter2-plaintext"


def other_connection(fake, name="PLC 9", gateway_id=OTHER_GATEWAY, **columns):
    return seed_connection(fake, name, gateway_id=gateway_id, **columns)


def far_asset(fake, connection_id, name="Far", asset_id="a9", **columns):
    seed(fake, "asset_instances", asset_id=asset_id, name=name,
         connection_id=connection_id, deleted=False, configured_by="board", **columns)
    return asset_id


def elsewhere(response, gateways=(OTHER_GATEWAY,), names=None):
    """The field every such response carries, checked for its shape.
    ``names``: ``{device key: name}`` of the gateways that registered with
    one."""
    field = response["applies_elsewhere"]
    assert list(field) == ["gateway_ids", "gateways", "called_on", "note", "not_checked"]
    assert field["gateway_ids"] == list(gateways)
    assert field["gateways"] == [{"gateway_id": g, "name": (names or {}).get(g)}
                                 for g in gateways]
    assert field["called_on"] == DEVICE_KEY
    assert isinstance(field["not_checked"], list)
    # the hint says the same in words: who applies the change, and when
    assert field["note"] in response["hint"]
    for item in field["not_checked"]:
        assert item in response["hint"]
    for gateway in gateways:
        assert f"gateway {gateway}" in field["note"] or f"{gateway}" in field["note"]
    assert "online" in field["note"] and f"gateway {DEVICE_KEY}" in field["note"]
    return field


# ------------------------------------------------------------ connections


async def test_a_connection_of_another_gateway_is_changed_and_keeps_its_gateway():
    fake, _, _, h = make()
    cid = other_connection(fake, port=102)
    preview = check(await h["update_connection"](
        connection_id=cid, changes={"host": "10.0.0.9"}, dry_run=True))
    assert preview["status"] == "dry_run", preview
    field = elsewhere(preview)
    assert "this call runs on" in field["note"] and "Applied, the change is saved" in field["note"]
    assert "gateway_id" not in preview["would_write"]
    assert writes(fake) == []

    response = check(await h["update_connection"](
        connection_id=cid, changes={"host": "10.0.0.9"}))
    assert response["status"] == "applied" and response["verified"] is True, response
    field = elsewhere(response)
    assert field["note"] == (
        f"Connection 'PLC 9' belongs to gateway {OTHER_GATEWAY}, and this call ran on "
        f"gateway {DEVICE_KEY}. The change is saved in the table: gateway {OTHER_GATEWAY} "
        "restarts the connection's session with the new settings when it is online (no "
        "gateway can tell whether another one is).")
    assert response["hint"].startswith("Saved. Connection 'PLC 9' belongs to gateway")
    assert response["hint"].endswith(
        f"Tell the user that gateway {OTHER_GATEWAY} applies the change when it is online.")
    # the row: only the change, never the gateway of the call
    payload = writes(fake, "connections")[-1]
    assert set(payload) == {"host", "connection_id", "deleted", "configured_by", "tsp"}
    row = fake.latest("connections", connection_id=cid)
    assert row["gateway_id"] == OTHER_GATEWAY and row["host"] == "10.0.0.9"
    assert row["port"] == 102 and row["configured_by"] == "agent"
    assert response["previous"]["gateway_id"] == OTHER_GATEWAY


async def test_what_was_not_checked_is_said_in_plain_words():
    fake, _, _, h = make()
    cid = other_connection(fake)
    # how the device is reached changes: nothing probed it from its gateway
    response = check(await h["update_connection"](
        connection_id=cid, changes={"host": "10.0.0.9"}, dry_run=True))
    reach, version, result = elsewhere(response)["not_checked"]
    assert reach == (
        f"whether gateway {OTHER_GATEWAY} reaches the device with these settings: "
        "nothing was probed, and a probe or scan through another gateway says nothing "
        f"about the network and hardware of gateway {OTHER_GATEWAY}")
    assert version == (
        f"the app version on gateway {OTHER_GATEWAY}: the settings were checked with "
        f"the rules of the version on gateway {DEVICE_KEY}")
    assert result == (
        f"the result: live_status and resolved_datapoints are written by gateway "
        f"{OTHER_GATEWAY} and stay as they are until it is online, so get_asset cannot "
        "confirm the change now")
    assert " Not checked: " in response["hint"]
    # a new interval or name does not change how the device is reached
    response = check(await h["update_connection"](
        connection_id=cid, changes={"collect_interval": 30}, dry_run=True))
    assert elsewhere(response)["not_checked"] == [result]
    # leaving demo mode means the device is read
    demo = other_connection(fake, "Demo PLC", demo_mode=True)
    response = check(await h["update_connection"](
        connection_id=demo, changes={"demo_mode": False}, dry_run=True))
    assert elsewhere(response)["not_checked"] == [reach, result]


async def test_this_gateways_own_connection_answers_as_before():
    fake, _, _, h = make()
    cid = seed_connection(fake, "PLC 1")
    aid = far_asset(fake, cid, name="Near", asset_id="a1")
    responses = [
        check(await h["update_connection"](connection_id=cid, changes={"host": "x"},
                                           dry_run=True)),
        check(await h["update_connection"](connection_id=cid, changes={"host": "x"})),
        check(await h["update_asset"](asset_id=aid, changes={"description": "x"})),
        check(await h["set_asset_datapoints"](
            asset_id=aid, datapoints=[{"name": "A", "address": "DB1.DBW0"}])),
        check(await h["delete_asset"](asset_id=aid)),
        check(await h["delete_connection"](connection_id=cid)),
    ]
    for response in responses:
        assert response["ok"] is True, response
        assert "applies_elsewhere" not in response
        assert "Not checked" not in response["hint"]
    assert "the gateway restarts the connection's session" in responses[1]["hint"]
    assert all("applies it when" not in (r["user_message"] or "") for r in fake.reported)


async def test_the_name_is_checked_on_the_connections_own_gateway():
    fake, _, _, h = make()
    cid = other_connection(fake, "PLC 9")
    other_connection(fake, "Press line")                      # same gateway as PLC 9
    seed_connection(fake, "Mixer")                            # this gateway
    other_connection(fake, "Oven", gateway_id=THIRD_GATEWAY)  # a third one
    clash = check(await h["update_connection"](connection_id=cid,
                                               changes={"name": "Press line"}))
    assert clash["code"] == "already_exists", clash
    assert clash["problems"] == [
        f"connection 'Press line' already exists on gateway {OTHER_GATEWAY}"]
    assert clash["connection"]["gateway_id"] == OTHER_GATEWAY
    # a name this gateway has is free on the other one: a warning, as ever
    free = check(await h["update_connection"](connection_id=cid, changes={"name": "Mixer"}))
    assert free["status"] == "applied", free
    assert free["warnings"] == [f"gateway {DEVICE_KEY} has a connection named 'Mixer' too"]
    # only its own gateway's names count for the similar-name warning
    seed_connection(fake, "oven")
    other_connection(fake, "OVEN")
    again = check(await h["update_connection"](connection_id=cid, changes={"name": "Oven"},
                                               dry_run=True))
    assert again["status"] == "dry_run", again
    assert sorted(again["warnings"]) == [
        "a similarly named connection 'OVEN' already exists",
        f"gateway {THIRD_GATEWAY} has a connection named 'Oven' too"]
    assert writes(fake, "connections")[-1]["name"] == "Mixer"


async def test_gateway_id_stays_protected_on_every_connection():
    fake, _, _, h = make()
    cid = other_connection(fake)
    mine = seed_connection(fake, "PLC 1")
    for connection_id, target in ((cid, DEVICE_KEY),          # to the gateway of the call
                                  (cid, THIRD_GATEWAY),       # to a third one
                                  (mine, OTHER_GATEWAY)):     # away from this one
        response = check(await h["update_connection"](
            connection_id=connection_id, changes={"gateway_id": target, "host": "x"}))
        assert response["code"] == "protected_column", response
        assert "done on the board" in response["hint"]
    assert writes(fake) == []
    # an echo of the connection's own gateway (a row read back) is ignored
    response = check(await h["update_connection"](
        connection_id=cid, changes={"gateway_id": str(OTHER_GATEWAY), "host": "x"}))
    assert response["status"] == "applied" and response["ignored"] == ["gateway_id"]
    assert set(response["changed_fields"]) == {"host"}
    assert fake.latest("connections", connection_id=cid)["gateway_id"] == OTHER_GATEWAY
    # no row of connections a tool writes carries another gateway's id
    assert all("gateway_id" not in payload for payload in writes(fake, "connections"))


async def test_a_connection_is_still_created_on_the_gateway_of_the_call_only():
    fake, _, _, h = make()
    fields = {"name": "PLC 3", "driver": "s7", "host": "10.0.0.3"}
    response = check(await h["create_connection"](
        fields={**fields, "gateway_id": OTHER_GATEWAY}))
    assert response["code"] == "protected_column", response
    response = check(await h["create_asset_with_connection"](
        connection={**fields, "gateway_id": OTHER_GATEWAY}, asset={}))
    assert response["code"] == "protected_column" and response["part"] == "connection"
    assert writes(fake) == []
    created = check(await h["create_connection"](fields=fields))
    assert fake.latest("connections", connection_id=created["connection_id"])[
        "gateway_id"] == DEVICE_KEY
    assert "applies_elsewhere" not in created


async def test_the_hook_sees_the_connection_with_its_own_gateway():
    seen = []

    def validate_connection(config, existing):
        seen.append((config.get("gateway_id"), (existing or {}).get("gateway_id")))
        return config, []

    fake, _, _, h = make(validate_connection=validate_connection)
    cid = other_connection(fake)
    check(await h["update_connection"](connection_id=cid, changes={"host": "x"}))
    assert seen == [(OTHER_GATEWAY, OTHER_GATEWAY)]

    def refuses(config, existing):
        return None, ["host must be an address"]

    fake, _, _, h = make(validate_connection=refuses)
    cid = other_connection(fake)
    response = check(await h["update_connection"](connection_id=cid, changes={"host": "x"}))
    assert response["code"] == "validation_error" and writes(fake) == []


async def test_a_connection_of_another_gateway_is_deleted():
    fake, _, _, h = make()
    cid = other_connection(fake)
    aid = far_asset(fake, cid)
    in_use = check(await h["delete_connection"](connection_id=cid))
    assert in_use["code"] == "in_use" and writes(fake) == []
    seed(fake, "asset_instances", asset_id=aid, deleted=True)

    preview = check(await h["delete_connection"](connection_id=cid, dry_run=True))
    assert preview["status"] == "dry_run" and writes(fake) == []
    field = elsewhere(preview)
    assert f"gateway {OTHER_GATEWAY} closes the connection when it is online" in field["note"]
    assert field["not_checked"] == []           # no asset is on it: nothing to check

    response = check(await h["delete_connection"](connection_id=cid))
    assert response["status"] == "deleted" and response["verified"] is True, response
    elsewhere(response)
    # undo: a connection is created on the gateway the call runs on
    assert f"through gateway {OTHER_GATEWAY}" in response["hint"]
    row = fake.latest("connections", connection_id=cid)
    assert row["deleted"] is True and row["gateway_id"] == OTHER_GATEWAY
    assert set(writes(fake, "connections")[-1]) == {
        "connection_id", "deleted", "configured_by", "tsp"}
    again = check(await h["delete_connection"](connection_id=cid))
    assert again["status"] == "no_change" and "applies_elsewhere" not in again
    # reviving it here would move it: the warning says so
    revived = check(await h["create_connection"](
        connection_id=cid, fields={"name": "PLC 9", "driver": "s7", "host": "10.0.0.1"},
        dry_run=True))
    assert revived["status"] == "dry_run"
    assert any(f"was a connection of gateway {OTHER_GATEWAY} and is created on gateway "
               f"{DEVICE_KEY}" in w for w in revived["warnings"]), revived["warnings"]


async def test_expected_tsp_guards_a_connection_of_another_gateway_too():
    fake, _, _, h = make()
    cid = other_connection(fake)
    for op, kwargs in (("update_connection", {"changes": {"host": "x"}}),
                       ("delete_connection", {})):
        response = check(await h[op](connection_id=cid,
                                     expected_tsp="2020-01-01T00:00:00Z", **kwargs))
        assert response["status"] == "conflict", op
    assert writes(fake) == []


async def test_a_name_is_this_gateways_first_and_never_a_guess():
    fake, _, _, h = make()
    theirs = other_connection(fake, "Line")
    # the only connection of that name: found, whichever gateway has it
    response = check(await h["update_connection"](
        connection_id="Line", changes={"collect_interval": 9}, dry_run=True))
    assert response["status"] == "dry_run"
    assert response["would_write"]["connection_id"] == theirs
    # two gateways have one each, this one none: the caller says which
    other_connection(fake, "Line", gateway_id=THIRD_GATEWAY)
    for op, kwargs in (("get_connection", {}),
                       ("update_connection", {"changes": {"collect_interval": 9}}),
                       ("delete_connection", {})):
        response = check(await h[op](connection_id="Line", **kwargs))
        assert response["code"] == "invalid_value", (op, response)
        assert response["problems"] == [
            f"2 connections are named 'Line' (on gateways {THIRD_GATEWAY}, {OTHER_GATEWAY})"]
        assert {m["gateway_id"] for m in response["matches"]} == {OTHER_GATEWAY,
                                                                   THIRD_GATEWAY}
    response = check(await h["create_asset"](
        fields={"name": "Packer 1", "connection_id": "Line"}))
    assert response["code"] == "invalid_value" and len(response["matches"]) == 2
    assert writes(fake) == []
    # with one of its own, the name means this gateway's
    mine = seed_connection(fake, "Line")
    response = check(await h["update_connection"](
        connection_id="Line", changes={"collect_interval": 9}))
    assert response["status"] == "applied" and response["connection_id"] == mine
    assert "applies_elsewhere" not in response
    response = check(await h["create_asset"](
        fields={"name": "Packer 1", "connection_id": "Line"}))
    assert response["status"] == "applied"
    assert response["applied"]["connection_id"] == mine


async def test_reading_names_the_gateway_and_how_to_change_it():
    fake, _, _, h = make()
    cid = other_connection(fake)
    aid = far_asset(fake, cid)
    response = check(await h["get_connection"](connection_id=cid))
    assert f"It belongs to gateway {OTHER_GATEWAY}" in response["hint"]
    assert "does not answer" in response["hint"]
    response = check(await h["get_asset"](asset_id=aid))
    assert f"It is collected by gateway {OTHER_GATEWAY}" in response["hint"]
    assert "does not answer" in response["hint"]
    assert "other gateway" not in json.dumps(response) and "other_gateway" not in json.dumps(
        response)


# ------------------------------------------------------------ secrets


def secret_fake():
    return FakeIronflock(device_key=DEVICE_KEY, identity_keys=MODEL_KEYS,
                         secret_columns={"connections": {"password"}})


async def test_secrets_of_another_gateways_connection_stay_hidden_and_kept():
    fake, _, _, h = make(secret_fake(), secret_columns=("password",))
    cid = other_connection(fake, password=SECRET)
    aid = far_asset(fake, cid)
    responses = [
        check(await h["get_connection"](connection_id=cid)),
        check(await h["update_connection"](connection_id=cid, changes={"host": "10.0.0.2"},
                                           dry_run=True)),
        # an echo of the masked secret is ignored and the stored one kept
        check(await h["update_connection"](
            connection_id=cid, changes={"password": "(set)", "host": "10.0.0.2"})),
        check(await h["get_asset"](asset_id=aid)),
        check(await h["update_asset"](asset_id=aid, changes={"description": "x"})),
        check(await h["delete_asset"](asset_id=aid)),
        check(await h["delete_connection"](connection_id=cid, dry_run=True)),
    ]
    assert "password" in responses[2]["ignored"]
    assert responses[2]["previous"]["password"] == "(set)"
    assert fake.latest("connections", connection_id=cid)["password"] == SECRET
    assert fake.latest("connections", connection_id=cid)["gateway_id"] == OTHER_GATEWAY
    # a value for a secret column is refused, whoever's connection it is
    refused = check(await h["update_connection"](
        connection_id=cid, changes={"password": "new-" + SECRET}))
    assert refused["code"] == "secret_rejected"
    responses.append(refused)
    # the delete nulls the secret, so a row revived later cannot inherit it
    deleted = check(await h["delete_connection"](connection_id=cid))
    assert deleted["status"] == "deleted", deleted
    assert deleted["previous"]["password"] == "(set)"
    responses.append(deleted)
    row = fake.latest("connections", connection_id=cid)
    assert row["deleted"] is True and row["password"] is None
    assert row["gateway_id"] == OTHER_GATEWAY
    # nothing that left the tools holds the secret or the platform's placeholder
    out = json.dumps([responses, fake.reported])
    assert SECRET not in out and "__secret__" not in out
    assert all(SECRET not in json.dumps(p) and "__secret__" not in json.dumps(p)
               for p in writes(fake))


# ------------------------------------------------------------ assets


async def test_an_asset_on_another_gateways_connection_is_changed():
    fake, _, _, h = make()
    cid = other_connection(fake)
    aid = far_asset(fake, cid)
    preview = check(await h["update_asset"](asset_id=aid, changes={"enabled": False},
                                            dry_run=True))
    assert preview["status"] == "dry_run" and writes(fake) == []
    assert "this call runs on" in elsewhere(preview)["note"]
    response = check(await h["update_asset"](asset_id=aid, changes={"enabled": False}))
    assert response["status"] == "applied", response
    field = elsewhere(response)
    assert field["note"] == (
        f"Asset 'Far' is on connection 'PLC 9' of gateway {OTHER_GATEWAY}, and this call "
        f"ran on gateway {DEVICE_KEY}. The change is saved in the table: gateway "
        f"{OTHER_GATEWAY} applies it to what it collects when it is online (no gateway "
        "can tell whether another one is).")
    assert len(field["not_checked"]) == 1 and field["not_checked"][0].startswith("the result:")
    assert fake.latest("asset_instances", asset_id=aid)["enabled"] is False
    # by name, and a rename (asset names are the project's, whatever the gateway)
    seed(fake, "asset_instances", asset_id="a1", name="Near", deleted=False)
    clash = check(await h["update_asset"](asset_id="Far", changes={"name": "Near"}))
    assert clash["code"] == "already_exists"
    renamed = check(await h["update_asset"](asset_id="Far", changes={"name": "Far 2"}))
    assert renamed["status"] == "applied" and "'Far 2'" in elsewhere(renamed)["note"]


async def test_the_datapoints_of_an_asset_on_another_gateways_connection():
    fake, _, _, h = make(validate_datapoint=driver_hook())
    cid = other_connection(fake)
    aid = far_asset(fake, cid)
    # what its gateway found on the device, as it listed it when it last ran
    seed(fake, "resolved_datapoints", asset_id=aid, datapoint_id="found_1", name="Found 1",
         address="DB1.DBW4", source="discovered", gateway_id=OTHER_GATEWAY, deleted=False)
    entries = [{"name": "Speed", "address": "DB1.DBW0", "data_type": "INT"},
               {"id": "found_1", "name": "Feed"}]
    preview = check(await h["set_asset_datapoints"](asset_id=aid, datapoints=entries,
                                                    dry_run=True))
    assert preview["status"] == "dry_run" and writes(fake) == []
    found, result = elsewhere(preview)["not_checked"]
    assert found == (
        f"what gateway {OTHER_GATEWAY} finds on the device: the entries were matched "
        "against the datapoint list it wrote when it last ran (1 datapoint(s)), which may "
        "differ when it is online again")
    assert result.startswith("the result:")
    response = check(await h["set_asset_datapoints"](asset_id=aid, datapoints=entries))
    assert response["status"] == "applied", response
    assert f"gateway {OTHER_GATEWAY} resolves the asset's list again" in elsewhere(
        response)["note"]
    assert response["datapoints"]["added"] == ["found_1", "speed"]
    # the app's rules run on the rows as ever: the connection's driver decides
    bad = check(await h["set_asset_datapoints"](
        asset_id=aid, datapoints=[{"name": "Bad", "address": "holding:1"}]))
    assert bad["code"] == "validation_error"
    same = check(await h["set_asset_datapoints"](asset_id=aid, datapoints=entries))
    assert same["status"] == "no_change" and "applies_elsewhere" not in same


async def test_an_asset_on_another_gateways_connection_is_deleted():
    fake, _, _, h = make()
    cid = other_connection(fake)
    aid = far_asset(fake, cid)
    seed(fake, "asset_datapoints", asset_id=aid, datapoint_id="speed", name="Speed",
         address="DB1.DBW0", deleted=False, configured_by="board")
    preview = check(await h["delete_asset"](asset_id=aid, dry_run=True))
    assert preview["status"] == "dry_run" and writes(fake) == []
    assert "stops collecting it" in elsewhere(preview)["note"]
    response = check(await h["delete_asset"](asset_id=aid))
    assert response["status"] == "deleted" and response["rows_written"] == 2, response
    elsewhere(response)
    assert "To undo, call create_asset" in response["hint"]
    assert fake.latest("asset_instances", asset_id=aid)["deleted"] is True
    assert fake.latest("asset_datapoints", asset_id=aid, datapoint_id="speed")["deleted"] is True
    # its connection is the other gateway's still, and can go now
    assert fake.latest("connections", connection_id=cid).get("deleted") is False
    response = check(await h["delete_connection"](connection_id=cid))
    assert response["status"] == "deleted"


async def test_an_asset_goes_on_a_connection_of_any_gateway():
    # An asset belongs to the project and reaches its gateway through its
    # connection: which connection it is on is a reference like its type,
    # whichever gateway the call runs on.
    fake, _, _, h = make(validate_datapoint=driver_hook())
    mine = seed_connection(fake, "PLC 1")
    theirs = other_connection(fake, "PLC 9")
    third = other_connection(fake, "PLC 5", gateway_id=THIRD_GATEWAY)
    tid = await new_type(h, S7_TYPE)

    created = check(await h["create_asset"](fields={
        "name": "Press 1", "connection_id": theirs, "asset_type_id": tid,
        "address_params": {"db": 3}}))
    assert created["status"] == "applied", created
    field = elsewhere(created)
    assert field["note"].startswith(
        f"Asset 'Press 1' goes on connection 'PLC 9' of gateway {OTHER_GATEWAY}")
    assert f"gateway {OTHER_GATEWAY} starts collecting it when it is online" in field["note"]
    aid = created["asset_id"]

    # to another gateway's connection: one lets go, the other takes over
    moved = check(await h["update_asset"](asset_id=aid, changes={"connection_id": third}))
    assert moved["status"] == "applied", moved
    field = elsewhere(moved, (THIRD_GATEWAY, OTHER_GATEWAY))
    assert field["note"] == (
        f"Asset 'Press 1' moves from connection 'PLC 9' of gateway {OTHER_GATEWAY} to "
        f"connection 'PLC 5' of gateway {THIRD_GATEWAY}, and this call ran on gateway "
        f"{DEVICE_KEY}. The change is saved in the table: gateway {OTHER_GATEWAY} stops "
        f"collecting it and gateway {THIRD_GATEWAY} starts collecting it, each when it is "
        "online (no gateway can tell whether another one is).")
    assert moved["hint"].endswith(
        f"Tell the user that gateways {THIRD_GATEWAY} and {OTHER_GATEWAY} apply the change "
        "when they are online.")
    # onto this gateway's: the other one lets go when it is online
    home = check(await h["update_asset"](asset_id=aid, changes={"connection_id": "PLC 1"}))
    assert home["status"] == "applied" and home["changed_fields"]["connection_id"][
        "to"] == mine
    field = elsewhere(home, (THIRD_GATEWAY,))
    assert "to connection 'PLC 1' of this gateway" in field["note"]
    assert f"gateway {THIRD_GATEWAY} stops collecting it when it is online" in field["note"]
    # away from this gateway's, and off any connection
    away = check(await h["update_asset"](asset_id=aid, changes={"connection_id": theirs},
                                         dry_run=True))
    assert f"gateway {OTHER_GATEWAY} starts collecting it" in elsewhere(away)["note"]
    check(await h["update_asset"](asset_id=aid, changes={"connection_id": theirs}))
    off = check(await h["update_asset"](asset_id=aid, changes={"connection_id": None}))
    assert off["status"] == "applied"
    assert "to no connection" in elsewhere(off)["note"]
    # the rows are judged as on any connection: an address the driver cannot read
    modbus = str(uuid.uuid4())
    seed(fake, "connections", connection_id=modbus, name="Meter line",
         gateway_id=OTHER_GATEWAY, driver="modbus", host="10.0.0.2", enabled=True,
         deleted=False, configured_by="board")
    refused = check(await h["update_asset"](asset_id=aid, changes={"connection_id": modbus}))
    assert refused["code"] == "validation_error", refused


async def test_two_connections_of_one_other_gateway():
    fake, _, _, h = make()
    first = other_connection(fake, "PLC 9")
    second = other_connection(fake, "PLC 8")
    aid = far_asset(fake, first)
    moved = check(await h["update_asset"](asset_id=aid, changes={"connection_id": second}))
    assert moved["status"] == "applied", moved
    field = elsewhere(moved)
    assert f"both of gateway {OTHER_GATEWAY}" in field["note"]


async def test_an_asset_on_a_deleted_or_missing_connection_is_nobodys():
    fake, _, _, h = make()
    cid = str(uuid.uuid4())
    seed(fake, "connections", connection_id=cid, name="Gone", gateway_id=OTHER_GATEWAY,
         driver="s7", host="10.0.0.1", deleted=True, configured_by="board")
    aid = far_asset(fake, cid)
    response = check(await h["update_asset"](asset_id=aid, changes={"description": "x"}))
    assert response["status"] == "applied" and "applies_elsewhere" not in response
    loose = far_asset(fake, str(uuid.uuid4()), name="Loose", asset_id="a2")
    response = check(await h["delete_asset"](asset_id=loose))
    assert response["status"] == "deleted" and "applies_elsewhere" not in response


async def test_a_connection_that_names_no_gateway():
    fake, _, _, h = make()
    cid = other_connection(fake, "Nobody's", gateway_id=None)
    response = check(await h["update_connection"](connection_id=cid, changes={"host": "x"}))
    assert response["status"] == "applied", response
    field = response["applies_elsewhere"]
    assert field["gateway_ids"] == []
    assert "belongs to no gateway" in field["note"]
    assert "nothing applies it until the connection names a gateway" in field["note"]
    assert "gateway_id" not in writes(fake, "connections")[-1]
    refused = check(await h["update_connection"](
        connection_id=cid, changes={"gateway_id": DEVICE_KEY}))
    assert refused["code"] == "protected_column"


# ------------------------------------------------- the gateway's name


def register(fake, gateway_id, name, **columns):
    """The row a gateway writes in ``gateway_registry`` at its start."""
    seed(fake, "gateway_registry", gateway_id=gateway_id, gateway_name=name,
         deleted=False, **columns)


NAMES = {OTHER_GATEWAY: "Hall 2 PC", THIRD_GATEWAY: "Line 3 PC"}


async def test_texts_name_the_gateway_as_users_know_it():
    # Users know a gateway by the name it registered with, not by its
    # device key. The toast names it; the field carries both (a call is
    # addressed with the key), and the hint tells the assistant the name.
    fake, _, _, h = make()
    register(fake, OTHER_GATEWAY, "Hall 2 old name", tsp="2026-01-01T00:00:00+00:00")
    for gateway, name in NAMES.items():
        register(fake, gateway, name)
    cid = other_connection(fake)
    third = other_connection(fake, "PLC 5", gateway_id=THIRD_GATEWAY)
    aid = far_asset(fake, cid)
    said = f"gateway 'Hall 2 PC' ({OTHER_GATEWAY})"

    got = check(await h["get_connection"](connection_id=cid))
    assert f"It belongs to {said}: call update_connection" in got["hint"], got
    got = check(await h["get_asset"](asset_id=aid))
    assert f"It is collected by {said}: call the changing tools" in got["hint"], got

    for dry_run in (True, False):
        response = check(await h["update_connection"](
            connection_id=cid, changes={"host": "10.0.0.9"}, dry_run=dry_run))
        field = elsewhere(response, names=NAMES)
        assert field["gateway_ids"] == [OTHER_GATEWAY]              # still the device key
        assert response["hint"].endswith(
            f"Tell the user that {said} applies the change when it is online.")
    assert fake.reported[-1]["user_message"] == (
        "AI assistant updated connection 'PLC 9': host '10.0.0.1' -> '10.0.0.9'. "
        "Gateway 'Hall 2 PC' applies it when it is online.")
    assert fake.reported[-1]["msg"].endswith("(Gateway 'Hall 2 PC' applies it when it is online)")

    refused = check(await h["update_connection"](
        connection_id=cid, changes={"gateway_id": DEVICE_KEY}))
    assert refused["hint"].startswith(f"The connection belongs to {said}."), refused

    # two gateways: an asset moved from one to the other
    moved = check(await h["update_asset"](asset_id=aid, changes={"connection_id": third}))
    elsewhere(moved, (THIRD_GATEWAY, OTHER_GATEWAY), names=NAMES)
    assert moved["hint"].endswith(
        f"Tell the user that gateways 'Line 3 PC' ({THIRD_GATEWAY}) and 'Hall 2 PC' "
        f"({OTHER_GATEWAY}) apply the change when they are online.")
    assert fake.reported[-1]["user_message"].endswith(
        " Gateways 'Line 3 PC' and 'Hall 2 PC' apply it when they are online.")

    gone = check(await h["delete_connection"](connection_id=cid))
    elsewhere(gone, names=NAMES)
    assert gone["hint"].endswith(
        "To undo, save it again on the board, or call create_connection with the values in "
        f"'previous' and the same connection_id through {said}: a connection is created on "
        "the gateway the call runs on."), gone
    assert fake.reported[-1]["user_message"] == (
        "AI assistant deleted connection 'PLC 9'. Gateway 'Hall 2 PC' applies it when it "
        "is online.")


class NoRegistry(FakeIronflock):
    """A platform on which ``gateway_registry`` cannot be read."""

    answer = None

    async def getHistory(self, table, params):
        if table == "gateway_registry":
            if self.answer is None:
                raise RuntimeError("no such table")
            return None
        return await super().getHistory(table, params)


async def test_a_gateway_without_a_name_is_named_by_its_number():
    # No row, a deleted row, a row without a name, a read that fails or
    # answers nothing: the texts fall back to the device key, and the tool
    # works as it does with a name.
    def nothing(fake):
        pass

    def deleted(fake):
        register(fake, OTHER_GATEWAY, "Hall 2 PC")
        seed(fake, "gateway_registry", gateway_id=OTHER_GATEWAY, deleted=True)

    def unnamed(fake):
        register(fake, OTHER_GATEWAY, "   ")
        register(fake, DEVICE_KEY, "This one")

    cases = [(None, nothing), (None, deleted), (None, unnamed),
             (NoRegistry, nothing), (NoRegistry, "no answer")]
    for platform, prepare in cases:
        fake = platform(device_key=DEVICE_KEY, identity_keys=MODEL_KEYS) if platform else None
        fake, _, _, h = make(fake)
        if prepare == "no answer":
            fake.answer = "none"
        else:
            prepare(fake)
        cid = other_connection(fake)
        got = check(await h["get_connection"](connection_id=cid))
        assert f"It belongs to gateway {OTHER_GATEWAY}: call" in got["hint"], got
        response = check(await h["update_connection"](
            connection_id=cid, changes={"host": "10.0.0.9"}))
        assert response["status"] == "applied" and response["verified"] is True, response
        field = elsewhere(response)
        assert field["gateways"] == [{"gateway_id": OTHER_GATEWAY, "name": None}]
        assert response["hint"].endswith(
            f"Tell the user that gateway {OTHER_GATEWAY} applies the change when it is "
            "online.")
        assert fake.reported[-1]["user_message"].endswith(
            f" Gateway {OTHER_GATEWAY} applies it when it is online.")


async def test_the_registry_is_read_only_for_a_change_another_gateway_applies():
    fake, _, _, h = make()
    mine = seed_connection(fake)
    check(await h["get_connection"](connection_id=mine))
    response = check(await h["update_connection"](
        connection_id=mine, changes={"host": "10.0.0.9"}))
    assert response["status"] == "applied" and "applies_elsewhere" not in response
    assert ("getHistory", "gateway_registry") not in fake.calls
    cid = other_connection(fake)
    check(await h["update_connection"](connection_id=cid, changes={"host": "10.0.0.9"}))
    assert fake.calls.count(("getHistory", "gateway_registry")) == 1      # once per call


# ------------------------------------------------------------ toasts


async def test_the_toast_says_which_gateway_applies_the_change():
    fake, _, _, h = make()
    cid = other_connection(fake)
    aid = far_asset(fake, cid)
    check(await h["update_connection"](connection_id=cid, changes={"host": "10.0.0.9"}))
    toast = fake.reported[-1]
    assert toast["level"] == "info"
    assert toast["user_message"] == (
        "AI assistant updated connection 'PLC 9': host '10.0.0.1' -> '10.0.0.9'. "
        f"Gateway {OTHER_GATEWAY} applies it when it is online.")
    assert toast["msg"].endswith(f"(Gateway {OTHER_GATEWAY} applies it when it is online)")
    check(await h["delete_asset"](asset_id=aid))
    assert fake.reported[-1]["user_message"] == (
        f"AI assistant deleted asset 'Far'. Gateway {OTHER_GATEWAY} applies it when it is "
        "online.")
    # a long change keeps the sentence: the list of changes is what gets cut
    long_text = "x" * 600
    check(await h["update_connection"](connection_id=cid, changes={"host": long_text}))
    message = fake.reported[-1]["user_message"]
    assert len(message) <= 500
    assert message.endswith(f" Gateway {OTHER_GATEWAY} applies it when it is online.")
    # a board form calling the tool gets the response, no toast
    count = len(fake.reported)
    response = check(await h["update_connection"](
        connection_id=cid, changes={"host": "10.0.0.7"}, configured_by="board"))
    assert response["status"] == "applied" and len(fake.reported) == count
    elsewhere(response)


async def test_a_failed_write_for_another_gateway_reports_what_landed():
    fake, _, _, h = make()
    cid = other_connection(fake)
    fake.fail_next("append_to_table")
    response = check(await h["update_connection"](connection_id=cid, changes={"host": "x"}))
    assert response["status"] == "failed" and response["code"] == "write_failed"
    assert fake.latest("connections", connection_id=cid)["host"] == "10.0.0.1"
