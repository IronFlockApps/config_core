"""Address parameters written as users type them on the board: ``db=11,
unit=3``. The tools read that text and the JSON object of earlier versions
alike (the rule mirrors collector_core's ``parse_address_params``), and an
app that opts in (``address_params_as_text``) has them write the text."""

import pytest

from config_core import model_rows as mr

from test_asset_model import check, make, new_type, seed, seed_connection, writes


@pytest.mark.parametrize("typed", [
    "db=11, unit=3", " DB = 11 ; unit=3 ", "db=11\nunit=3", '{"db": 11, "unit": 3}',
    {"db": 11, "unit": 3},
])
def test_both_forms_read_alike(typed):
    assert mr.parse_address_params(typed) == ({"db": 11, "unit": 3}, [])


def test_the_text_form_reads_numbers_text_and_quotes():
    params, problems = mr.parse_address_params(
        'db=11, offset=2.5, line=Line 2, code=007, node="ns=2;s=A, B"')
    assert problems == []
    assert params == {"db": 11, "offset": 2.5, "line": "Line 2", "code": "007",
                      "node": "ns=2;s=A, B"}
    for empty in ("", "  ", "{}", {}):
        assert mr.parse_address_params(empty) == ({}, []), empty
    assert mr.parse_address_params(None) == (None, [])


@pytest.mark.parametrize("text, says", [
    ("db", "not a name=value pair"), ("db=", "has no value"), ("db=1, db=2", "given twice"),
    ("d-b=1", "not a valid parameter name"), ('x="abc', "not closed"),
    ("{db: 11}", "name=value pairs such as db=11, unit=3"),
])
def test_text_that_is_no_address_parameters_says_why(text, says):
    params, problems = mr.parse_address_params(text)
    assert problems and says in problems[0], problems


def test_the_text_form_reads_back_what_it_writes():
    for params in ({"db": 11, "unit": 3}, {"offset": 2.5}, {"line": "Line 2"},
                   {"node": "ns=2;s=A,B"}, {"code": "007"}, {"text": "11"}, {}):
        assert mr.parse_address_params(mr.format_address_params(params)) == (params, [])
    assert mr.format_address_params({"db": 11, "unit": 3}) == "db=11, unit=3"


async def test_the_tools_take_the_text_and_write_an_object_by_default():
    fake, _, _, h = make()
    cid = seed_connection(fake)
    tid = await new_type(h)
    response = check(await h["create_asset"](
        fields={"name": "Packer 2", "connection_id": cid, "asset_type_id": tid,
                "address_params": "db=12"}))
    assert response["status"] == "applied", response
    assert writes(fake, "asset_instances")[-1]["address_params"] == {"db": 12}


async def test_an_app_that_opts_in_gets_the_text_written():
    fake, _, _, h = make(address_params_as_text=True)
    cid = seed_connection(fake)
    tid = await new_type(h)
    response = check(await h["create_asset"](
        fields={"name": "Packer 2", "connection_id": cid, "asset_type_id": tid,
                "address_params": {"db": 12}}))
    assert response["status"] == "applied", response
    aid = response["asset_id"]
    assert writes(fake, "asset_instances")[-1]["address_params"] == "db=12"
    # the same parameters in the other form change nothing
    for same in ("db=12", {"db": 12}, '{"db": 12}', " db = 12 "):
        response = check(await h["update_asset"](asset_id=aid, changes={"address_params": same}))
        assert response["status"] == "no_change", (same, response)


async def test_a_row_the_board_saved_as_text_is_read_as_the_gateway_reads_it():
    fake, _, _, h = make()
    cid = seed_connection(fake)
    tid = await new_type(h)
    seed(fake, "asset_instances", asset_id="a1", name="Packer 1", connection_id=cid,
         asset_type_id=tid, address_params="db=11", configured_by="board")
    asset = check(await h["get_asset"](asset_id="a1"))
    assert asset["ok"] is True and "checks" not in asset, asset
    # a parameter missing from the text is named
    seed(fake, "asset_instances", asset_id="a1", name="Packer 1", connection_id=cid,
         asset_type_id=tid, address_params="unit=3", configured_by="board")
    asset = check(await h["get_asset"](asset_id="a1"))
    assert any("'db'" in c for c in asset["checks"]), asset
    response = check(await h["update_asset"](asset_id="a1", changes={"address_params": "db=11"}))
    assert response["status"] == "applied", response
    response = check(await h["update_asset"](asset_id="a1", changes={"address_params": "unit=4"}))
    assert response["code"] == "validation_error" and "'db'" in " ".join(response["problems"])
    assert "db=11, unit=3" in response["hint"]
