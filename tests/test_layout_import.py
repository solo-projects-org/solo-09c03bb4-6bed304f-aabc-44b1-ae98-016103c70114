"""Tests for the strict plot-layout CSV parser."""

import pytest

from layout_import import parse_layout_csv
from csv_import import TrialImportError


def test_parses_demo_layout_utf8_bom():
    raw = (
        "﻿试点,区组,小区号,品种,实收面积（亩）\n"
        "济南,1,101,济麦22,1.25\n"
        "济南,1,102,山农28,1.20\n"
        "济南,2,103,济麦22,1.25\n"
        "济南,2,104,山农28,1.20\n"
        "德州,1,201,济麦22,1.10\n"
        "德州,1,202,山农28,1.15\n"
    ).encode("utf-8")
    parsed = parse_layout_csv(raw)
    assert parsed.row_count == 6
    assert parsed.sites == tuple(sorted(("济南", "德州")))
    assert parsed.varieties == tuple(sorted(("山农28", "济麦22")))
    assert parsed.blocks == (("济南", "1"), ("济南", "2"), ("德州", "1"))
    assert set(parsed.site_varieties["济南"]) == {"山农28", "济麦22"}
    assert parsed.plots[0] == ("济南", "1", 101, "济麦22", "1.25", 2)


def test_english_headers_and_gb18030():
    text = (
        "site,block,plot,variety,area\n"
        "S1,B1,1,A,1.0\nS1,B1,2,B,1.1\n"
        "S1,B2,3,A,1.0\nS1,B2,4,B,1.1\n"
    )
    parsed = parse_layout_csv(text.encode("gb18030"))
    assert parsed.row_count == 4
    assert parsed.plots[1][2] == 2


def test_missing_required_column_lists_all_names():
    with pytest.raises(TrialImportError) as exc:
        parse_layout_csv("试点,区组,品种\n济南,1,A\n".encode())
    message = str(exc.value)
    assert "小区号" in message and "实收面积" in message


@pytest.mark.parametrize("area", ["0", "-1.5", "abc", "", "NaN", "Inf"])
def test_area_must_be_positive_finite(area):
    raw = f"试点,区组,小区号,品种,实收面积（亩）\n济南,1,1,A,{area}\n".encode()
    with pytest.raises(TrialImportError):
        parse_layout_csv(raw)


def test_duplicate_plot_number_rejected_even_across_sites():
    raw = (
        "试点,区组,小区号,品种,实收面积（亩）\n"
        "济南,1,7,A,1\n济南,1,8,B,1\n"
        "德州,1,7,A,1\n"
    ).encode()
    with pytest.raises(TrialImportError) as exc:
        parse_layout_csv(raw)
    assert "小区号" in str(exc.value)
    assert "唯一" in str(exc.value)


def test_non_integer_plot_number_rejected():
    raw = (
        "试点,区组,小区号,品种,实收面积（亩）\n"
        "济南,1,7A,A,1\n"
    ).encode()
    with pytest.raises(TrialImportError):
        parse_layout_csv(raw)


def test_blocks_of_site_must_share_variety_set():
    raw = (
        "试点,区组,小区号,品种,实收面积（亩）\n"
        "济南,1,1,A,1\n济南,1,2,B,1\n"
        "济南,2,3,A,1\n济南,2,4,C,1\n"
    ).encode()
    with pytest.raises(TrialImportError) as exc:
        parse_layout_csv(raw)
    message = str(exc.value)
    assert "品种" in message and "济南" in message
    assert "B" in message and "C" in message


def test_duplicate_variety_within_block_rejected():
    raw = (
        "试点,区组,小区号,品种,实收面积（亩）\n"
        "济南,1,1,A,1\n济南,1,2,A,1.5\n"
    ).encode()
    with pytest.raises(TrialImportError) as exc:
        parse_layout_csv(raw)
    assert "每个品种在每个区组只能有一个小区" in str(exc.value)


def test_different_sites_may_use_same_block_names_and_varieties():
    raw = (
        "试点,区组,小区号,品种,实收面积（亩）\n"
        "济南,1,1,A,1\n济南,1,2,B,1\n"
        "德州,1,3,A,1\n德州,1,4,B,1\n"
    ).encode()
    parsed = parse_layout_csv(raw)
    assert parsed.row_count == 4


def test_empty_and_short_rows():
    with pytest.raises(TrialImportError):
        parse_layout_csv(b"")
    with pytest.raises(TrialImportError) as exc:
        parse_layout_csv(
            "试点,区组,小区号,品种,实收面积（亩）\n济南,1,1\n".encode()
        )
    assert "列数不足" in str(exc.value)
    raw = (
        "试点,区组,小区号,品种,实收面积（亩）\n"
        "\n,,,\n济南,1,1,A,1\n"
    ).encode()
    assert parse_layout_csv(raw).row_count == 1


def test_demo_sample_file_is_valid():
    from pathlib import Path

    sample = Path(__file__).resolve().parents[1] / "samples" / "plot_weighing_demo.csv"
    parsed = parse_layout_csv(sample.read_bytes())
    assert parsed.row_count == 12
    assert len(parsed.sites) == 2
