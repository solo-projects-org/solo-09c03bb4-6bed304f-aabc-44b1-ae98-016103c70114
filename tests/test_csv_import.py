"""Tests for strict CSV import."""

import pytest

from csv_import import TrialImportError, parse_trial_csv


def test_parses_standard_headers_and_utf8_bom():
    raw = "﻿年份,试点,品种,亩产\n2024,济南,济麦22,712.5\n2024,济南,山农28,705\n".encode("utf-8")
    parsed = parse_trial_csv(raw)
    assert parsed.year == "2024"
    assert parsed.sites == ("济南",)
    assert parsed.varieties == ("山农28", "济麦22")
    assert parsed.plots[0] == ("济南", "济麦22", "712.5", 2)


def test_parses_gb18030_and_english_headers():
    text = "site,variety,yield\nA,P1,100\nA,P2,90\nB,P1,101\n"
    parsed = parse_trial_csv(text.encode("gb18030"))
    assert parsed.row_count == 3


def test_missing_required_column_is_rejected():
    with pytest.raises(TrialImportError) as exc:
        parse_trial_csv("试点,品种\n济南,济麦22\n".encode())
    assert "亩产" in str(exc.value)


def test_duplicate_site_variety_is_rejected_with_line_number():
    raw = "试点,品种,亩产\n济南,济麦22,700\n济南,济麦22,701\n".encode()
    with pytest.raises(TrialImportError) as exc:
        parse_trial_csv(raw)
    assert "第 3 行" in str(exc.value)


def test_multiple_years_rejected():
    raw = "年份,试点,品种,亩产\n2023,济南,A,700\n2024,济南,B,701\n".encode()
    with pytest.raises(TrialImportError) as exc:
        parse_trial_csv(raw)
    assert "年份" in str(exc.value)
    assert "2023" in str(exc.value) and "2024" in str(exc.value)


def test_negative_or_text_yield_rejected():
    for value in ("-1", "abc"):
        raw = f"试点,品种,亩产\n济南,A,{value}\n".encode()
        with pytest.raises(TrialImportError):
            parse_trial_csv(raw)


def test_blank_rows_ignored():
    raw = "试点,品种,亩产\n济南,A,700\n\n,,\n聊城,A,701\n".encode()
    parsed = parse_trial_csv(raw)
    assert parsed.row_count == 2


def test_empty_file_rejected():
    with pytest.raises(TrialImportError):
        parse_trial_csv(b"")
    with pytest.raises(TrialImportError):
        parse_trial_csv("试点,品种,亩产\n".encode())


def test_short_row_rejected():
    raw = "试点,品种,亩产\n济南,A\n".encode()
    with pytest.raises(TrialImportError) as exc:
        parse_trial_csv(raw)
    assert "列数不足" in str(exc.value)
