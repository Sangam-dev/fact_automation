"""The sale-order form map must stay honest about the captured window."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from execution.forms.form_map import (
    DERIVED_KINDS,
    FormMapError,
    compile_file,
    compile_form_map,
    dump_json,
    load_form_map,
)

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "config" / "forms" / "sale_order.source.json"
COMMITTED = ROOT / "config" / "forms" / "sale_order.json"
DUMPS = [
    ROOT / "scripts" / "uia" / "first_part.json",
    ROOT / "scripts" / "uia" / "second_part.json",
]
CAPTURES = {"first_part", "second_part"}


@pytest.fixture(scope="module")
def form():
    if not all(path.is_file() for path in DUMPS):
        pytest.skip("private FACT form-map captures are not present")
    return compile_file(SOURCE, DUMPS)


def test_every_header_field_resolves_in_every_capture(form):
    assert form.header
    for spec in form.header:
        assert set(spec.resolved) == CAPTURES, spec.key
        for resolved in spec.resolved.values():
            assert resolved.path
            assert resolved.control_type


def test_writable_fields_have_an_editable_control(form):
    for spec in form.header:
        if spec.kind in DERIVED_KINDS:
            continue
        for capture, resolved in spec.resolved.items():
            assert resolved.writable, f"{spec.key} not writable in {capture}"


def test_application_derived_values_are_disabled_in_the_capture(form):
    derived = {spec.key for spec in form.header if spec.kind == "derived"}
    assert {"customer_name", "document_class_description", "exchange_rate"} <= derived
    for key in derived:
        enabled = {capture: r.enabled for capture, r in form.field(key).resolved.items()}
        assert enabled == dict.fromkeys(CAPTURES, False), key


def test_date_value_is_read_from_the_inner_edit(form):
    # deOa_date is a wrapper pane; the captured value sits on the nested Edit.
    resolved = form.field("order_date").resolved["first_part"]
    assert resolved.control_type == "Pane"
    assert resolved.inner_path
    assert resolved.value == "2083/03/32"


def test_grid_columns_are_matched_to_headers(form):
    grid = form.grid
    assert grid is not None
    assert len(grid.columns) == 13
    assert grid.row_index_base == 1
    for column in grid.columns:
        assert column.header_label, column.name
    assert grid.column("quantity").header_label == "Quantity "
    assert grid.column("Rate ").name == "Rate"


def test_grid_cells_are_virtualized_by_horizontal_scroll(form):
    cells = {column.name: set(column.resolved_cells) for column in form.grid.columns}
    # The two screenshots differ only by scroll position; that is why the map
    # records per-capture cell paths instead of one fixed path per column.
    assert cells["Quantity"] == {"first_part"}
    assert cells["UOM"] == {"first_part"}
    assert cells["Expected Delivery Date"] == {"second_part"}
    assert cells["Product Code"] == CAPTURES
    assert all(form.grid.virtualized.values())


def test_actions_are_resolved(form):
    resolved = form.actions.resolved
    assert set(resolved) == {"save_new", "save_close", "copy_button", "cancel"}
    for capture in CAPTURES:
        assert resolved["save_new"][capture].control_type == "Button"


@pytest.mark.parametrize(
    ("ids", "error"), [(["field", "field"], "ambiguous"), (["other"], "not in the captured window")]
)
def test_invalid_field_selectors_are_rejected(ids, error):
    source = {
        "form_id": "test",
        "title_contains": "Test",
        "process": "test.exe",
        "header": [{"key": "field", "label": "Field", "automation_id": "field", "kind": "text"}],
    }
    controls = [{"automation_id": value, "path": str(i)} for i, value in enumerate(ids)]
    dumps = {"fixture": {"windows": [{"uia": {"children": controls}}]}}
    with pytest.raises(FormMapError, match=error):
        compile_form_map(source, dumps)


def test_committed_map_round_trips_through_the_loader():
    loaded = load_form_map(COMMITTED)
    assert json.loads(dump_json(loaded)) == json.loads(COMMITTED.read_text(encoding="utf-8"))
    assert loaded.field("order_date").resolved["first_part"].control_type == "Pane"


def test_committed_map_matches_the_source_and_dumps(form):
    actual = json.loads(dump_json(form))
    expected = json.loads(COMMITTED.read_text(encoding="utf-8"))
    for data in (actual, expected):
        for capture in data["captures"]:
            capture["file"] = Path(capture["file"]).name
    assert actual == expected, "config/forms/sale_order.json is stale"
