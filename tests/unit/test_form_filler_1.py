from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from execution.scripts import form_filler_1


PROJECT_ROOT = Path(__file__).resolve().parents[2]
SAMPLE_PATH = PROJECT_ROOT / "execution" / "scripts" / "sample.json"


def test_updated_sample_payload_normalizes_and_validates() -> None:
    sample = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))

    header, lines, errors = form_filler_1.check(sample)

    assert errors == []
    assert header["proforma_no"] == "TEST"
    assert header["customer_order_no"] == "2222"
    assert header["customer_code"] == "CE-1008"
    assert header["remarks"] == "hello world"
    assert len(lines) == 3
    assert [line["unitcode"] for line in lines] == ["BAG", "MT", "MT"]


def test_flat_sample_aliases_and_items_are_normalized() -> None:
    payload = {
        "quotation_no": "TEST",
        "order_no": "2222",
        "order_date": "2024-01-01",
        "due_date": "2024-02-01",
        "currency": "NPR",
        "customer_id": "CE-CUS2542",
        "salesman_id": "1534",
        "items": [
            {
                "product_code": "BRM-003",
                "quantity": 2,
                "unitcode": "BAG",
                "rate": 5,
            }
        ],
    }

    header, lines, errors = form_filler_1.check(payload)

    assert errors == []
    assert header["proforma_no"] == "TEST"
    assert header["customer_order_no"] == "2222"
    assert header["expected_delivery_date"] == "2024-02-01"
    assert header["customer_code"] == "CE-CUS2542"
    assert header["salesman_code"] == "1534"
    assert len(lines) == 1
    assert lines[0]["unitcode"] == "BAG"


def test_canonical_header_and_lines_payload_is_still_supported() -> None:
    payload = {
        "header": {"proforma_no": "TEST", "currency": "NPR"},
        "lines": [
            {
                "product_code": "BRM-003",
                "quantity": 2,
                "rate": 5,
                "unitcode": "BAG",
            }
        ],
    }

    header, lines, errors = form_filler_1.check(payload)

    assert errors == []
    assert header == payload["header"]
    assert lines == payload["lines"]


def test_unknown_unit_code_is_rejected_before_filling() -> None:
    payload = {
        "header": {},
        "lines": [
            {"product_code": "BRM-003", "quantity": 2, "unitcode": "BOX"}
        ],
    }

    _, _, errors = form_filler_1.check(payload)

    assert any("unitcode must be one of" in error for error in errors)


def test_uom_label_extracts_selected_unit_not_conversion_text() -> None:
    assert form_filler_1.uom_label("2. MT    (1 MT = 20.0000 Bags)") == "MT"
    assert form_filler_1.uom_label("1. Bags (1 Bags = 1.0000 Bags)") == "Bags"


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_line_numbers_are_rejected(value):
    _, _, errors = form_filler_1.check({
        "lines": [{"product_code": "P1", "unitcode": "BAG", "quantity": value, "rate": value}]
    })
    assert len(errors) == 2


def test_filler_attaches_to_the_verified_fact_window(monkeypatch):
    from desktop.windows import window as windows

    title = "FACT - Sale Order - Add"
    monkeypatch.setattr(form_filler_1, "_top_windows", lambda: [(1, title), (2, title), (3, title)])
    monkeypatch.setattr(form_filler_1, "_window_process_id", lambda hwnd: hwnd)
    monkeypatch.setattr(windows, "process_path", lambda pid: "other.exe" if pid == 3 else "FACTERPNG.exe")
    wrapped = SimpleNamespace(
        element_info=SimpleNamespace(process_id=2), is_visible=lambda: True, window_text=lambda: title
    )
    desktop = SimpleNamespace(window=lambda handle: SimpleNamespace(wrapper_object=lambda: wrapped))
    monkeypatch.setenv("FACT_SCRIPT_WINDOW_HANDLE", "2")
    assert form_filler_1.find_sale_order(desktop) is wrapped

    monkeypatch.setenv("FACT_SCRIPT_WINDOW_HANDLE", "3")
    with pytest.raises(form_filler_1.Stop, match="verified FACT"):
        form_filler_1.find_sale_order(desktop)

    monkeypatch.delenv("FACT_SCRIPT_WINDOW_HANDLE")
    with pytest.raises(form_filler_1.Stop, match="found 2"):
        form_filler_1.find_sale_order(desktop)


def test_grid_lookup_uses_scoped_name_and_preserves_variant_spellings():
    calls = []
    cell = SimpleNamespace(window_text=lambda: "Product Code   row 2")

    def descendants(**criteria):
        calls.append(criteria)
        return [] if "title" in criteria else [cell]

    form = object.__new__(form_filler_1.Form)
    form.win = SimpleNamespace(descendants=descendants)
    assert form.cell("Product Code", 2) is cell
    assert calls == [
        {"control_type": "DataItem", "title": "Product Code row 2"},
        {"control_type": "DataItem"},
    ]


def test_duplicate_dialog_ids_still_block_input(monkeypatch):
    monkeypatch.setattr(form_filler_1, "controls_by_id", lambda *args: [object(), object()])
    with pytest.raises(form_filler_1.Stop, match="matched 2 controls"):
        form_filler_1.dialog_control(object(), "btnOK")


def test_final_header_uses_one_batch_and_preserves_date_field_order(monkeypatch):
    form = object.__new__(form_filler_1.Form)
    form.win = object()
    calls = []

    def control(auto_id, value, top=0):
        return SimpleNamespace(
            element_info=SimpleNamespace(automation_id=auto_id),
            window_text=lambda: value,
            rectangle=lambda: SimpleNamespace(top=top, left=0),
        )

    def query(window, ids, control_type):
        assert window is form.win
        assert ids == ("NepDateEdit", "peCustcode", "txtCustname")
        assert control_type == "Edit"
        calls.append(ids)
        return [
            control("NepDateEdit", "2026-12-11", top=30),
            control("txtCustname", "Customer name"),
            control("peCustcode", "C123"),
            control("NepDateEdit", "2026-12-10", top=10),
        ]

    monkeypatch.setattr(form_filler_1, "_controls_by_ids", query)
    monkeypatch.setattr(form_filler_1, "obey_hotkeys", lambda _where: None)
    fields = [
        ("order_date", "NepDateEdit", 0, None, "2026-12-10"),
        ("proforma_date", "NepDateEdit", 1, None, "2026-12-11"),
        ("customer_code", "peCustcode", 0, "txtCustname", "C123"),
    ]
    form.verify_header(fields)
    assert len(calls) == 1

    fields[-1] = ("customer_code", "peCustcode", 0, "txtCustname", "C456")
    with pytest.raises(form_filler_1.Stop, match="customer_code: typed 'C456'"):
        form.verify_header(fields)


@pytest.mark.parametrize("popup", [False, True])
def test_fill_runs_popup_check_after_each_commit_and_reads_header_at_the_end(monkeypatch, popup):
    events = []
    edit = SimpleNamespace(is_enabled=lambda: True)
    form = SimpleNamespace(
        win=SimpleNamespace(set_focus=lambda: None),
        edit=lambda *_args: edit,
        type_text=lambda value: events.append(value),
        cell=lambda *_args: object(),
        cell_value=lambda column, _row: {"Product Code": "P1", "Product Description": "Product"}[column],
        verify_header=lambda fields: events.append(("read-back", [field[0] for field in fields])),
    )

    def settle(field):
        events.append(("settle", field))
        if popup:
            raise form_filler_1.Stop("FACT refused currency")

    monkeypatch.setattr(form_filler_1, "Form", lambda: form)
    monkeypatch.setattr(form_filler_1, "agent_click", lambda *_args: None)
    monkeypatch.setattr(form_filler_1, "agent_press", lambda key, _where: events.append(key))
    monkeypatch.setattr(form_filler_1, "refresh_baseline", lambda: None)
    monkeypatch.setattr(form_filler_1, "settle", settle)
    monkeypatch.setattr(form_filler_1.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        form_filler_1, "fill_quantity_dialog", lambda *_args: events.append("quantity")
    )
    payload = {
        "header": {"currency": "NPR", "customer_code": "C123"},
        "lines": [{"product_code": "P1", "quantity": 1, "unitcode": "BAG"}],
    }
    if popup:
        with pytest.raises(form_filler_1.Stop, match="FACT refused currency"):
            form_filler_1.fill(payload)
        assert events == ["NPR", "Tab", ("settle", "currency")]
    else:
        form_filler_1.fill(payload)
        assert events == [
            "NPR", "Tab", ("settle", "currency"),
            "C123", "Tab", ("settle", "customer_code"),
            "P1", "Tab", ("settle", "line 1 product_code"), "Tab", "quantity",
            ("read-back", ["currency", "customer_code"]),
        ]
