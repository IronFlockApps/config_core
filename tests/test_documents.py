"""The public, store-free parser of datapoint documents
(``parse_datapoint_document``): the rules of put_type and
set_asset_datapoints without a store, through the same code."""

import asyncio

import pytest

from config_core import (
    DatapointDocument,
    datapoint_context,
    parse_datapoint_document,
    parse_datapoint_document_async,
)
from config_core.model_rows import row_columns

from test_asset_model import PACKER, check, make, seed_connection

TYPE_DOC = """
name: Energy meter
defaults:
  slave_id: "{unit}"
  word_order: big
datapoints:
  - name: Voltage L1
    address: "input:0"
    data_type: REAL
    unit: V
  - id: power_total
    name: Power total
    address: "input:52"
    data_type: REAL
    word_order: little
"""


def test_a_type_document_becomes_full_rows():
    doc = parse_datapoint_document(TYPE_DOC)
    assert isinstance(doc, DatapointDocument)
    assert doc.ok and doc.kind == "type" and doc.problems == []
    assert doc.header == {"name": "Energy meter"}
    assert doc.generated_ids == {"Voltage L1": "voltage_l1"}
    assert doc.defaults == {"protocol": {"slave_id": "{unit}", "word_order": "big"}}
    by_id = {r["datapoint_id"]: r for r in doc.rows}
    assert list(by_id) == ["voltage_l1", "power_total"]          # document order
    assert set(by_id["voltage_l1"]) == {"datapoint_id", *row_columns("type")}
    assert by_id["voltage_l1"]["protocol"] == {"slave_id": "{unit}", "word_order": "big"}
    assert by_id["power_total"]["protocol"] == {"slave_id": "{unit}", "word_order": "little"}
    assert by_id["voltage_l1"]["unit"] == "V" and by_id["power_total"]["unit"] is None
    assert doc.sources["power_total"]["word_order"] == "little"   # the entry as written


@pytest.mark.parametrize("document", [
    "- {name: temp, address: 'DB1.DBD0', data_type: REAL, interval: 10}",
    {"datapoints": [{"name": "temp", "address": "DB1.DBD0", "data_type": "REAL",
                     "interval": 10}]},
    [{"name": "temp", "address": "DB1.DBD0", "data_type": "REAL", "interval": 10}],
])
def test_an_asset_list_in_every_form(document):
    doc = parse_datapoint_document(document)
    assert doc.ok and doc.kind == "asset"
    row = doc.rows[0]
    assert row["datapoint_id"] == "temp" and row["protocol"] == {"interval": 10}
    assert "change_detection" in row


def test_level_forces_the_kind_and_defaults_may_come_separately():
    doc = parse_datapoint_document("- {name: a, address: '1'}", level="type")
    assert doc.kind == "type" and "change_detection" not in doc.rows[0]
    doc = parse_datapoint_document("- {name: a, address: '1'}", level="asset",
                                   defaults={"invert": True})
    assert doc.rows[0]["protocol"] == {"invert": True}
    doc = parse_datapoint_document({"defaults": {"invert": True}, "datapoints": []},
                                   defaults={"invert": False})
    assert doc.problems == ["defaults is given twice"]
    assert parse_datapoint_document([], level="device").problems == [
        'level must be "type" or "asset"']


def test_document_problems_are_named_and_collected():
    doc = parse_datapoint_document("name: X\nprotocol: s7\ndatapoints: []")
    assert doc.problems == ["protocol: a type names no protocol - the connection decides "
                            "the driver"]
    doc = parse_datapoint_document("name: X\ndatapoint: []")
    assert any("did you mean 'datapoints'" in p for p in doc.problems)
    assert any(p.startswith("datapoints is required") for p in doc.problems)
    doc = parse_datapoint_document("description: no name\ndatapoints: []")
    assert doc.problems == ["the type needs a name"]
    doc = parse_datapoint_document("- name: [unclosed")
    assert not doc.ok and "YAML" in doc.problems[0]
    doc = parse_datapoint_document(
        "- {name: a, address: '1'}\n"
        "- {address: '2'}\n"                       # no name, no id
        "- {id: Bad-Id, name: b}\n"                # not a new id
        "- {id: a, name: c}\n"                     # a is taken by the first entry
        "- {name: d, scale: lots}\n"               # a core value of the wrong kind
        "- {name: e, deleted: true}\n")            # an edit of an asset's list
    assert [r["datapoint_id"] for r in doc.rows] == ["a"] and doc.deleted == ["e"]
    text = "\n".join(doc.problems)
    for expected in ("datapoint #2: needs a name", "'Bad-Id' is invalid",
                     "'a' is given twice", "datapoint d: scale:"):
        assert expected in text, (expected, text)
    doc = parse_datapoint_document("name: T\ndatapoints: [{name: e, deleted: true}]")
    assert doc.problems[0].startswith("datapoint e: deleted is not a key of a type")


def test_new_ids_follow_put_types_rule_and_never_reuse_a_taken_one_in_any_case():
    doc = parse_datapoint_document("- {name: c, address: '1'}\n- {name: c, address: '2'}")
    assert doc.ok and [r["datapoint_id"] for r in doc.rows] == ["c", "c_2"]
    # known ids: kept in any shape, never generated again, in any case
    doc = parse_datapoint_document(
        "- {id: PV_B1, unit: bar}\n- {name: PV B1, address: '3'}", level="asset",
        known_ids=["PV_B1"])
    assert doc.ok, doc.problems
    assert [r["datapoint_id"] for r in doc.rows] == ["PV_B1", "pv_b1_2"]
    assert doc.generated_ids == {"PV B1": "pv_b1_2"}
    # an explicit new id that differs from a known one only in case is refused
    doc = parse_datapoint_document("- {id: pv_b1, name: x}", level="asset",
                                   known_ids=["PV_B1"])
    assert "only in case" in doc.problems[0]
    # without known ids an id in upper case is a new id given explicitly:
    # accepted since 3.1 (a type keeps a migrated machine's old tag name)
    doc = parse_datapoint_document("- {id: PV_B1, name: x}")
    assert doc.ok and doc.rows[0]["datapoint_id"] == "PV_B1", doc.problems
    # ... but it must still be well formed: letters, digits, underscores
    for bad in ("PV-B1", "PV.B1", "PV B1", "x" * 65):
        doc = parse_datapoint_document(f"- {{id: '{bad}', name: x}}")
        assert "a new id must match" in doc.problems[0], bad
    # and two ids of one list never differ only in case, whichever comes first
    doc = parse_datapoint_document("- {id: PV_B1, name: x}\n- {id: pv_b1, name: y}")
    assert "only in case" in doc.problems[0], doc.problems
    doc = parse_datapoint_document("- {id: pv_b1, name: x}\n- {id: Pv_B1, name: y}")
    assert "only in case" in doc.problems[0], doc.problems
    # an id made from a name stays lower case and avoids every given id in any case
    doc = parse_datapoint_document("- {id: PV_B1, name: x}\n- {name: PV B1, address: '1'}")
    assert doc.ok and [r["datapoint_id"] for r in doc.rows] == ["PV_B1", "pv_b1_2"]
    # ... and an explicit id after it may not be its twin in another case
    doc = parse_datapoint_document("- {name: PV B1, address: '1'}\n- {id: PV_B1, name: x}")
    assert "only in case" in doc.problems[0], doc.problems


def test_name_rules_per_level_and_deleted_entries():
    doc = parse_datapoint_document("name: T\ndatapoints: [{id: speed, address: '1'}]")
    assert doc.rows[0]["name"] == "speed"          # a type datapoint is named by its id
    doc = parse_datapoint_document("- {id: speed, address: '1'}")
    assert doc.problems == ["datapoint speed: a datapoint only this asset has needs a name"]
    doc = parse_datapoint_document("- {id: speed, address: '1'}", known_ids=["speed"])
    assert doc.ok and doc.rows[0]["name"] is None  # a deviation of a known datapoint
    doc = parse_datapoint_document("- {id: speed, deleted: true}", known_ids=["speed"])
    assert doc.ok and doc.rows == [] and doc.deleted == ["speed"]


def test_preset_keys_are_a_warning_not_a_problem():
    doc = parse_datapoint_document("name: P\npreset: PackML\npreset_version: '3'\ndatapoints: []")
    assert doc.ok and "write_preset_type" in doc.warnings[0]


def test_the_hook_is_called_per_row_with_put_types_context():
    seen = {"parse": [], "put": []}

    def hook_for(key):
        def validate_datapoint(datapoint, context):
            seen[key].append((dict(datapoint), dict(context)))
            if datapoint.get("unit") == "Volt":
                return None, ["write V, not Volt"]
            return {**datapoint, "data_type": (datapoint.get("data_type") or "").lower()
                    or None}, []
        return validate_datapoint

    document = TYPE_DOC.replace("unit: V", "unit: Volt")
    doc = parse_datapoint_document(document, validate_datapoint=hook_for("parse"))
    assert doc.problems == ["datapoint voltage_l1: write V, not Volt"]
    assert [r["datapoint_id"] for r in doc.rows] == ["power_total"]
    assert doc.rows[0]["data_type"] == "real"      # the hook's normalized row

    async def through_put_type():
        fake, _, _, h = make(validate_datapoint=hook_for("put"))
        response = check(await h["put_type"](document=document))
        assert response["problems"] == doc.problems
        response = check(await h["put_type"](document=TYPE_DOC))
        assert response["status"] == "applied"
        return fake, response["asset_type_id"]

    fake, tid = asyncio.run(through_put_type())
    good = parse_datapoint_document(TYPE_DOC, validate_datapoint=hook_for("parse"),
                                    asset_type_id=tid)
    written = {r["datapoint_id"]: r for r in fake.rows("asset_type_datapoints")}
    for row in good.rows:
        stored = written[row["datapoint_id"]]
        assert {c: stored.get(c) for c in row_columns("type")} == \
            {c: row[c] for c in row_columns("type")}
    parse_context = seen["parse"][-1][1]
    put_context = seen["put"][-1][1]
    assert set(parse_context) == set(put_context)
    assert parse_context == put_context
    assert parse_context["inherited"] is False and parse_context["resolved"] is None


def test_an_asset_context_names_the_driver_and_fills_the_parameters():
    seen = []

    def validate_datapoint(datapoint, context):
        seen.append(context)
        return datapoint, []

    doc = parse_datapoint_document(
        "- {name: Temp, address: 'DB{db}.DBD0', data_type: REAL, note: '{{raw}}'}",
        validate_datapoint=validate_datapoint,
        connection={"connection_id": "c1", "driver": "s7"},
        asset={"asset_id": "a1", "address_params": {"db": 11.0}})
    assert doc.ok
    context = seen[0]
    assert context["level"] == "asset" and context["driver"] == "s7"
    assert context["merged"]["address"] == "DB{db}.DBD0"        # as stored
    assert context["resolved"]["address"] == "DB11.DBD0"        # as the gateway reads it
    assert context["resolved"]["protocol"] == {"note": "{raw}"}  # {{ }} are literal braces
    assert context == datapoint_context(
        "asset", "temp", context["merged"], asset=context["asset"],
        connection=context["connection"])


def test_a_malformed_placeholder_is_a_problem_as_in_put_type():
    doc = parse_datapoint_document("name: T\ndatapoints: [{name: A, address: 'DB{d b}'}]")
    assert "not a valid address parameter name" in doc.problems[0]


def test_async_hooks_need_the_async_variant():
    async def validate_datapoint(datapoint, context):
        return None, ["no"]

    doc = parse_datapoint_document("- {name: a, address: '1'}",
                                   validate_datapoint=validate_datapoint)
    assert "async" in doc.problems[0] and doc.rows == []
    doc = asyncio.run(parse_datapoint_document_async(
        "- {name: a, address: '1'}", validate_datapoint=validate_datapoint))
    assert doc.problems == ["datapoint a: no"]


def test_the_packer_example_parses_as_put_type_writes_it():
    async def written():
        fake, _, _, h = make()
        seed_connection(fake)
        response = check(await h["put_type"](document=PACKER))
        return {r["datapoint_id"]: r for r in fake.rows("asset_type_datapoints")}, response

    rows, response = asyncio.run(written())
    doc = parse_datapoint_document(PACKER)
    assert doc.generated_ids == response["generated_ids"]
    assert {r["datapoint_id"] for r in doc.rows} == set(rows)
    for row in doc.rows:
        stored = rows[row["datapoint_id"]]
        for column in row_columns("type"):
            assert stored.get(column) == row[column], column


def test_a_type_document_that_names_a_parent_is_refused():
    for key in ("parent", "parent_type_id"):
        doc = parse_datapoint_document(f"name: T\n{key}: base\ndatapoints: []")
        assert doc.problems == [
            f"{key}: asset types do not derive from each other - to start from a type, "
            "copy it: read it with get_type, leave out id, give it a new name and write "
            "it with put_type"]
        assert doc.header == {"name": "T"}
