"""CSV import for regional variety trials.

The importer is strict on purpose: a malformed or contradictory table should
not silently change an ordering conclusion.  Every rejected row is reported
with its one-based line number.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

MAX_ROWS = 50_000
YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")

FIELD_ALIASES = {
    "site": {
        "试点",
        "试点名称",
        "试验点",
        "试验地点",
        "地点",
        "site",
        "location",
        "trialsite",
    },
    "variety": {
        "品种",
        "品种名称",
        "品种名",
        "variety",
        "cultivar",
        "name",
    },
    "yield": {
        "亩产",
        "亩产量",
        "产量",
        "亩产kg",
        "亩产kg亩",
        "亩产(kg)",
        "亩产(kg/亩)",
        "亩产(公斤)",
        "亩产(公斤/亩)",
        "产量kg",
        "yield",
        "yieldkg",
        "yield(kg)",
    },
    "year": {"年份", "年度", "试验年份", "year"},
}


class TrialImportError(ValueError):
    """Raised when a trial CSV cannot be accepted."""


@dataclass(frozen=True)
class ParsedTrial:
    plots: tuple[tuple[str, str, str, int], ...]  # site, variety, yield, row_no
    year: str | None
    sites: tuple[str, ...]
    varieties: tuple[str, ...]

    @property
    def row_count(self) -> int:
        return len(self.plots)


def _normalize_header(value: str) -> str:
    return (
        value.replace("﻿", "")
        .strip()
        .lower()
        .replace(" ", "")
        .replace("　", "")
        .replace("（", "(")
        .replace("）", ")")
    )


def decode_csv(raw: bytes) -> str:
    if not raw:
        raise TrialImportError("文件为空，请上传区试 CSV 文件。")
    if b"\x00" in raw[:4096]:
        raise TrialImportError("文件包含空字节，不是可读取的 CSV 文本。")
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise TrialImportError("无法识别文件编码，请使用 UTF-8 或 GB18030 编码的 CSV。")


def _detect_dialect(text: str) -> csv.Dialect:
    sample = text[:8192]
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        return csv.excel


def _build_column_map(header: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for index, cell in enumerate(header):
        normalized = _normalize_header(cell)
        for field, aliases in FIELD_ALIASES.items():
            if field not in mapping and normalized in aliases:
                mapping[field] = index
                break
    missing = [name for name in ("site", "variety", "yield") if name not in mapping]
    if missing:
        labels = {"site": "试点", "variety": "品种", "yield": "亩产"}
        raise TrialImportError(
            "表头缺少必需列：" + "、".join(labels[name] for name in missing)
            + "。请使用包含“试点、品种、亩产”的列名。"
        )
    return mapping


def _parse_yield(value: str, row_no: int) -> Decimal:
    cleaned = value.strip().replace(",", "").replace("，", "")
    if not cleaned:
        raise TrialImportError(f"第 {row_no} 行亩产为空。")
    try:
        parsed = Decimal(cleaned)
    except InvalidOperation as exc:
        raise TrialImportError(
            f"第 {row_no} 行亩产“{value.strip()}”不是有效数字。"
        ) from exc
    if not parsed.is_finite() or parsed < 0:
        raise TrialImportError(f"第 {row_no} 行亩产必须是非负有限数字。")
    return parsed


def parse_trial_csv(raw: bytes) -> ParsedTrial:
    text = decode_csv(raw)
    reader = csv.reader(io.StringIO(text, newline=""), _detect_dialect(text))
    try:
        header = next(reader)
    except StopIteration as exc:
        raise TrialImportError("文件没有表头。") from exc

    columns = _build_column_map(header)
    last_needed = max(columns.values())

    plots: list[tuple[str, str, str, int]] = []
    seen: dict[tuple[str, str], int] = {}
    years: set[str] = set()
    year_present = "year" in columns

    for row in reader:
        row_no = reader.line_num
        if not row or all(not cell.strip() for cell in row):
            continue
        if len(row) <= last_needed:
            raise TrialImportError(f"第 {row_no} 行列数不足。")

        site = row[columns["site"]].strip()
        variety = row[columns["variety"]].strip()
        if not site:
            raise TrialImportError(f"第 {row_no} 行试点为空。")
        if not variety:
            raise TrialImportError(f"第 {row_no} 行品种为空。")

        yield_value = _parse_yield(row[columns["yield"]], row_no)

        if year_present:
            year_value = row[columns["year"]].strip()
            if not year_value:
                raise TrialImportError(f"第 {row_no} 行年份为空。")
            if not YEAR_RE.match(year_value):
                raise TrialImportError(
                    f"第 {row_no} 行年份“{year_value}”不是四位年份。"
                )
            years.add(year_value)
            if len(years) > 1:
                raise TrialImportError(
                    "同一份文件包含多个年份（" + "、".join(sorted(years)) + "），"
                    "请每年单独上传。"
                )

        key = (site, variety)
        if key in seen:
            raise TrialImportError(
                f"第 {row_no} 行与第 {seen[key]} 行重复：试点“{site}”中品种"
                f"“{variety}”出现了两次。请先合并重复记录。"
            )
        seen[key] = row_no
        plots.append((site, variety, str(yield_value), row_no))

        if len(plots) > MAX_ROWS:
            raise TrialImportError(f"数据超过 {MAX_ROWS} 行，请拆分后再上传。")

    if not plots:
        raise TrialImportError("文件没有有效数据行。")
    if year_present and len(years) > 1:
        raise TrialImportError(
            "同一份文件包含多个年份（" + "、".join(sorted(years)) + "），"
            "请每年单独上传。"
        )

    year = next(iter(years)) if years else None
    sites = tuple(sorted({site for site, _, _, _ in plots}))
    varieties = tuple(sorted({variety for _, variety, _, _ in plots}))
    return ParsedTrial(
        plots=tuple(plots),
        year=year,
        sites=sites,
        varieties=varieties,
    )
