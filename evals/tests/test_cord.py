"""CORD v2 loader tests (3.1). All data here is synthetic (`fixtures/cord_synthetic.json`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from intake_evals.cord import (
    DATASET,
    DEV_SAMPLE_SEED,
    DEV_SAMPLE_SIZE,
    OVERLAY_FILE,
    REVISION,
    CordFormatError,
    Correction,
    Exclusion,
    Overlay,
    apply_correction,
    dev_sample_ids,
    load_overlay,
    load_split,
    map_gt_parse,
    split_dir,
    write_split,
)
from intake_schemas.receipt import AddOn, LineItem, Receipt

FIXTURE = Path(__file__).with_name("fixtures") / "cord_synthetic.json"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic"  # not a decodable image; the loader only stores paths
JPEG = b"\xff\xd8\xff" + b"synthetic"


def _rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = json.loads(FIXTURE.read_text(encoding="utf-8"))["rows"]
    return rows


def _unpack(root: Path, rows: list[dict[str, Any]] | None = None) -> Path:
    rows = _rows() if rows is None else rows
    dest = split_dir("dev", root)
    write_split(((PNG, json.dumps(r)) for r in rows), "dev", dest)
    return dest


def _overlay(**kwargs: object) -> Overlay:
    return Overlay.model_validate(
        {"dataset": DATASET, "revision": REVISION, "version": "test", "audited": False, **kwargs}
    )


def test_committed_overlay_v0_is_empty_and_pinned() -> None:
    overlay = load_overlay(OVERLAY_FILE)
    assert overlay.version == "v0"
    assert overlay.revision == REVISION
    assert overlay.exclusions == () and overlay.corrections == ()
    assert overlay.audited is False  # v0 predates the label audit (ADR 0016)


def test_multi_item_menu_keeps_indonesian_numbers_as_strings() -> None:
    mapped = map_gt_parse(_rows()[0]["gt_parse"])
    assert mapped.receipt == Receipt(
        line_items=[
            LineItem(name="KOPI SUSU TEST", quantity="2", unit_price="12.500", price="25.000"),
            LineItem(name="ROTI BAKAR TEST", quantity="1", price="1.500,00"),
        ],
        subtotal="26.500",
        tax="2.650",
        service_charge="1.325",
        total="30.475",
        cash="50.000",
        change="19.525",
    )
    assert not mapped.dropped


def test_single_menu_object_and_missing_sections_map_to_null() -> None:
    mapped = map_gt_parse(_rows()[1]["gt_parse"])
    assert mapped.receipt.line_items == [LineItem(name="ES TEH TEST", quantity="1x", price="8,000")]
    assert mapped.receipt.total == "8,000"
    assert mapped.receipt.subtotal is None and mapped.receipt.tax is None
    assert mapped.receipt.cash is None and mapped.receipt.change is None


def test_sub_items_become_add_ons_and_void_and_unmapped_labels_are_dropped() -> None:
    """receipt-v3: `menu.sub` (one object or a list) is the item's add-ons, in label order, never
    line items of their own."""
    mapped = map_gt_parse(_rows()[2]["gt_parse"])
    assert [i.name for i in mapped.receipt.line_items] == ["MIE AYAM TEST", "NASI TEST"]
    assert mapped.receipt.line_items[0].add_ons == [AddOn(name="EXTRA PANGSIT", price="3.000")]
    assert mapped.receipt.line_items[1].add_ons == [
        AddOn(name="TELUR"),
        AddOn(name="SAMBAL", quantity="1"),
    ]
    assert mapped.receipt.total == "28.000"
    assert mapped.dropped == {
        "menu.num": 1,
        "menu.discountprice": 1,
        "void_menu.nm": 1,
        "void_menu.price": 1,
        "total.creditcardprice": 1,
        "total.menuqty_cnt": 1,
    }


def test_list_values_join_sections_merge_and_blank_is_null() -> None:
    mapped = map_gt_parse(_rows()[3]["gt_parse"])
    assert mapped.receipt.line_items == [
        LineItem(name="NASI GORENG SPESIAL TEST", quantity="1", price="35.000")
    ]
    assert mapped.receipt.subtotal == "35.000"
    assert mapped.receipt.discount == "-5.000"
    assert mapped.receipt.cash is None  # "" is not printed text
    assert mapped.dropped == {
        "menu.num": 1,
        "menu (entry with no mapped field)": 1,
        "sub_total.etc": 1,
    }


def test_sub_item_fields_outside_the_mapping_are_dropped_and_counted() -> None:
    gt = {
        "menu": {
            "nm": "TEA",
            "price": "19.000",
            "sub": [{"nm": "Ice", "unitprice": "1.000", "etc": "x"}, {"etc": "only"}],
        }
    }
    mapped = map_gt_parse(gt)
    assert mapped.receipt.line_items[0].add_ons == [AddOn(name="Ice")]
    assert mapped.dropped == {
        "menu.sub.unitprice": 1,
        "menu.sub.etc": 2,
        "menu.sub (entry with no mapped field)": 1,
    }


def test_a_non_object_sub_item_is_a_format_error() -> None:
    """Negative: `menu.sub` must hold objects, as `menu` must."""
    with pytest.raises(CordFormatError, match=r"menu\.sub"):
        map_gt_parse({"menu": {"nm": "TEA", "sub": ["Ice"]}})


def test_conflicting_duplicate_label_is_a_format_error() -> None:
    gt = {"total": [{"total_price": "10.000"}, {"total_price": "12.000"}]}
    with pytest.raises(CordFormatError, match="labelled twice"):
        map_gt_parse(gt)


def test_non_string_value_is_a_format_error() -> None:
    with pytest.raises(CordFormatError, match=r"menu\.price"):
        map_gt_parse({"menu": {"nm": "X", "price": {"a": "1"}}})


def test_write_and_load_split(tmp_path: Path) -> None:
    dest = _unpack(tmp_path)
    loaded = load_split("dev", root=tmp_path, overlay=_overlay())
    assert loaded.all_ids == (
        "cord-v2-dev-0003",
        "cord-v2-dev-0007",
        "cord-v2-dev-0012",
        "cord-v2-dev-0020",
    )
    assert [s.id for s in loaded.samples] == list(loaded.all_ids)
    first = loaded.samples[0]
    assert first.split == "dev"
    assert first.image_path == dest / "images" / "cord-v2-dev-0003.png"
    assert first.image_path.read_bytes() == PNG
    assert loaded.overlay_version == "test" and loaded.revision == REVISION
    assert loaded.labels_audited is False
    assert "menu.sub.nm" not in loaded.dropped  # mapped to add-ons since receipt-v3
    assert sum(len(i.add_ons) for s in loaded.samples for i in s.truth.line_items) == 3


def test_jpeg_suffix_and_row_index_fallback(tmp_path: Path) -> None:
    rows = [{"gt_parse": {"total": {"total_price": "1"}}}]  # no meta
    write_split(iter([(JPEG, json.dumps(rows[0]))]), "test", split_dir("test", tmp_path))
    loaded = load_split("test", root=tmp_path, overlay=_overlay())
    assert loaded.samples[0].id == "cord-v2-test-0000"
    assert loaded.samples[0].image_path.suffix == ".jpg"


def test_missing_snapshot_says_how_to_fetch(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="fetch_cord"):
        load_split("dev", root=tmp_path, overlay=_overlay())


def test_duplicate_image_id_is_refused(tmp_path: Path) -> None:
    row = _rows()[0]
    with pytest.raises(CordFormatError, match="duplicate"):
        _unpack(tmp_path, [row, row])


def test_overlay_exclusion_and_correction(tmp_path: Path) -> None:
    _unpack(tmp_path)
    overlay = _overlay(
        exclusions=[Exclusion(id="cord-v2-dev-0012", reason="synthetic: label unreadable")],
        corrections=[
            Correction(
                id="cord-v2-dev-0003",
                path="total",
                was="30.475",
                value="30.500",
                reason="synthetic: printed total differs",
            ),
            Correction(
                id="cord-v2-dev-0003",
                path="line_items[1].unit_price",
                was=None,
                value="1.500,00",
                reason="synthetic: unit price printed but unlabelled",
            ),
        ],
    )
    loaded = load_split("dev", root=tmp_path, overlay=overlay)
    assert "cord-v2-dev-0012" in loaded.all_ids
    assert "cord-v2-dev-0012" not in {s.id for s in loaded.samples}
    assert [e.id for e in loaded.excluded] == ["cord-v2-dev-0012"]
    fixed = loaded.samples[0].truth
    assert fixed.total == "30.500"
    assert fixed.line_items[1].unit_price == "1.500,00"
    # An excluded document's dropped labels are not counted.
    assert "void_menu.nm" not in loaded.dropped


def test_correction_whose_was_no_longer_matches_is_refused() -> None:
    receipt = Receipt(total="10.000")
    stale = Correction(id="cord-v2-dev-0001", path="total", was="9.000", value="1", reason="r")
    with pytest.raises(CordFormatError, match="no longer matches"):
        apply_correction(receipt, stale)


def test_correction_to_a_missing_path_is_refused() -> None:
    bad = Correction(
        id="cord-v2-dev-0001", path="line_items[0].price", was=None, value="1", reason="r"
    )
    with pytest.raises(CordFormatError, match="no field"):
        apply_correction(Receipt(), bad)


def test_correction_can_replace_the_item_list() -> None:
    fix = Correction(
        id="cord-v2-dev-0001",
        path="line_items",
        was=[],
        value=[{"name": "A", "quantity": None, "unit_price": None, "price": "1"}],
        reason="synthetic: item missing from the label",
    )
    assert apply_correction(Receipt(), fix).line_items == [LineItem(name="A", price="1")]


def test_overlay_entry_matching_no_sample_is_refused(tmp_path: Path) -> None:
    _unpack(tmp_path)
    typo = _overlay(exclusions=[Exclusion(id="cord-v2-dev-0099", reason="r")])
    with pytest.raises(CordFormatError, match="cord-v2-dev-0099"):
        load_split("dev", root=tmp_path, overlay=typo)


def test_correction_to_an_excluded_sample_is_refused(tmp_path: Path) -> None:
    _unpack(tmp_path)
    both = _overlay(
        exclusions=[Exclusion(id="cord-v2-dev-0007", reason="r")],
        corrections=[
            Correction(id="cord-v2-dev-0007", path="total", was="8,000", value="8", reason="r")
        ],
    )
    with pytest.raises(CordFormatError, match="cord-v2-dev-0007"):
        load_split("dev", root=tmp_path, overlay=both)


def test_overlay_file_checks(tmp_path: Path) -> None:
    path = tmp_path / "overlay.json"
    base = {"dataset": DATASET, "revision": REVISION, "version": "v1", "audited": False}
    path.write_text(json.dumps({**base, "revision": "0" * 40}), encoding="utf-8")
    with pytest.raises(CordFormatError, match="is for"):
        load_overlay(path)
    path.write_text(json.dumps({**base, "exclusions": [{"id": "dev-3", "reason": "r"}]}))
    with pytest.raises(CordFormatError, match="not a CORD v2 sample id"):
        load_overlay(path)
    path.write_text(json.dumps({**base, "exclusions": [{"id": "cord-v2-dev-0001", "reason": ""}]}))
    with pytest.raises(ValueError, match="reason"):
        load_overlay(path)


def test_overlay_must_say_whether_it_is_audited(tmp_path: Path) -> None:
    path = tmp_path / "overlay.json"
    path.write_text(json.dumps({"dataset": DATASET, "revision": REVISION, "version": "v1"}))
    with pytest.raises(ValueError, match="audited"):
        load_overlay(path)


def test_overlay_hash_changes_with_content() -> None:
    empty = _overlay()
    one = _overlay(exclusions=[Exclusion(id="cord-v2-dev-0001", reason="r")])
    assert empty.sha256() == _overlay().sha256()
    assert empty.sha256() != one.sha256()


def test_dev_sample_is_seeded_stable_and_ignores_input_order() -> None:
    ids = [f"cord-v2-dev-{i:04d}" for i in range(100)]
    first = dev_sample_ids(ids)
    assert len(first) == DEV_SAMPLE_SIZE == len(set(first))
    assert first == tuple(sorted(first))
    assert dev_sample_ids(list(reversed(ids))) == first
    assert dev_sample_ids(ids, seed=DEV_SAMPLE_SEED) == first
    assert dev_sample_ids(ids, seed=DEV_SAMPLE_SEED + 1) != first


def test_dev_sample_pinned_draw() -> None:
    # Pins `random.Random(seed).sample` over sorted ids: if Python changed the algorithm, the
    # selection sample would change silently. Values recorded from this implementation.
    ids = [f"cord-v2-dev-{i:04d}" for i in range(10)]
    assert dev_sample_ids(ids, n=3, seed=1) == PINNED_DRAW


def test_dev_sample_too_large_is_refused() -> None:
    with pytest.raises(ValueError, match="asked for 31"):
        dev_sample_ids([f"cord-v2-dev-{i:04d}" for i in range(30)], n=31)


PINNED_DRAW = ("cord-v2-dev-0001", "cord-v2-dev-0002", "cord-v2-dev-0004")


def test_an_entry_with_only_sub_items_is_no_item() -> None:
    """Negative: sub-items under an entry with no item field don't make an all-null item."""
    mapped = map_gt_parse({"menu": [{"nm": "TEA", "price": "1"}, {"sub": [{"nm": "Ice"}]}]})
    assert [i.name for i in mapped.receipt.line_items] == ["TEA"]
    assert mapped.dropped == {
        "menu (entry with no mapped field)": 1,
        "menu.sub (under an entry with no mapped field)": 1,
    }
