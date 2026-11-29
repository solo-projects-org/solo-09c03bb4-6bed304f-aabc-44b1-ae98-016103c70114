"""Strict CSV parser for plot harvesting layouts.

A layout describes every plot of a weighing batch: which site and block it
belongs to, its plot number (unique within the whole batch), the variety sown
on it and its harvested area in mu (which must be positive).

The same strictness rules as the trial-yield importer apply: a malformed or
contradictory table is rejected as a whole and every error reports the
one-based line number.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from csv_import import TrialImportError, decode_csv

MAX_ROWS = 50_000
PLOT_NO_RE = re.compile(r"^\d+$")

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
    "block": {
        "区组",
        "区组号",
        "区组编号",
        "重复",
        "重复组",
        "block",
        "replicate",
        "rep",
    },
    "plot": {
        "小区号",
        "小区编号",
        "小区",
        "plot",
        "plotno",
        "plotnumber",
        "plotid",
    },
    "variety": {
        "品种",
        "品种名称",
        "品种名",
        "variety",
        "cultivar",
        "name",
    },
    "area": {
        "实收面积",
        "实收面积(亩)",
        "实收面积（亩）",
        "面积",
        "面积(亩)",
        "面积（亩）",
        "收获面积",
        "area",
        "areamu",
        "harvestedarea",
        "harvestarea",
    },
}

# (site, block, plot_no, variety, area_text, row_no)
LayoutPlot = tuple[str, str, int, str, str, int]


@dataclass(frozen=True)
class ParsedLayout:
    plots: tuple[LayoutPlot, ...]
    sites: tuple[str, ...]
    blocks: tuple[tuple[str, str], ...]  # (site, block) in first-seen order
    varieties: tuple[str, ...]
    site_varieties: dict[str, tuple[str, ...]]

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
    missing = [
        name
        for name in ("site", "block", "plot", "variety", "area")
        if name not in mapping
    ]
    if missing:
        labels = {
            "site": "试点",
            "block": "区组",
            "plot": "小区号",
            "variety": "品种",
            "area": "实收面积（亩）",
        }
        raise TrialImportError(
            "表头缺少必需列：" + "、".join(labels[name] for name in missing)
            + "。请使用包含“试点、区组、小区号、品种、实收面积（亩）”的列名。"
        )
    return mapping


def _parse_area(value: str, row_no: int) -> Decimal:
    cleaned = value.strip().replace(",", "").replace("，", "")
    if not cleaned:
        raise TrialImportError(f"第 {row_no} 行实收面积为空。")
    try:
        parsed = Decimal(cleaned)
    except InvalidOperation as exc:
        raise TrialImportError(
            f"第 {row_no} 行实收面积“{value.strip()}”不是有效数字。"
        ) from exc
    if not parsed.is_finite() or parsed <= 0:
        raise TrialImportError(
            f"第 {row_no} 行实收面积必须是大于 0 的有限数字（亩）。"
        )
    return parsed


def parse_layout_csv(raw: bytes) -> ParsedLayout:
    text = decode_csv(raw)
    reader = csv.reader(io.StringIO(text, newline=""), _detect_dialect(text))
    try:
        header = next(reader)
    except StopIteration as exc:
        raise TrialImportError("文件没有表头。") from exc

    columns = _build_column_map(header)
    last_needed = max(columns.values())

    plots: list[LayoutPlot] = []
    plot_no_seen: dict[int, int] = {}
    plot_key_seen: dict[tuple[str, str, str], int] = {}
    # site -> block -> set of varieties, preserving encounter order
    site_blocks: dict[str, dict[str, list[str]]] = {}
    block_order: list[tuple[str, str]] = []
    block_seen: set[tuple[str, str]] = set()
    all_varieties: set[str] = set()

    for row in reader:
        row_no = reader.line_num
        if not row or all(not cell.strip() for cell in row):
            continue
        if len(row) <= last_needed:
            raise TrialImportError(f"第 {row_no} 行列数不足。")

        site = row[columns["site"]].strip()
        block = row[columns["block"]].strip()
        plot_cell = row[columns["plot"]].strip()
        variety = row[columns["variety"]].strip()
        if not site:
            raise TrialImportError(f"第 {row_no} 行试点为空。")
        if not block:
            raise TrialImportError(f"第 {row_no} 行区组为空。")
        if not plot_cell:
            raise TrialImportError(f"第 {row_no} 行小区号为空。")
        if not PLOT_NO_RE.match(plot_cell):
            raise TrialImportError(
                f"第 {row_no} 行小区号“{plot_cell}”必须是正整数。"
            )
        plot_no = int(plot_cell)
        if plot_no <= 0:
            raise TrialImportError(
                f"第 {row_no} 行小区号必须是大于 0 的整数。"
            )
        if not variety:
            raise TrialImportError(f"第 {row_no} 行品种为空。")

        area = _parse_area(row[columns["area"]], row_no)

        if plot_no in plot_no_seen:
            raise TrialImportError(
                f"第 {row_no} 行小区号 {plot_no} 与第 {plot_no_seen[plot_no]} "
                "行重复：小区号在整个批次内必须唯一。"
            )
        plot_no_seen[plot_no] = row_no

        plot_key = (site, block, variety)
        if plot_key in plot_key_seen:
            raise TrialImportError(
                f"第 {row_no} 行与第 {plot_key_seen[plot_key]} 行重复："
                f"试点“{site}”区组“{block}”中品种“{variety}”出现了两次，"
                "每个品种在每个区组只能有一个小区。"
            )
        plot_key_seen[plot_key] = row_no

        blocks_of_site = site_blocks.setdefault(site, {})
        if block not in blocks_of_site:
            blocks_of_site[block] = []
            block_order.append((site, block))
            block_seen.add((site, block))
        if variety not in blocks_of_site[block]:
            blocks_of_site[block].append(variety)
        all_varieties.add(variety)

        plots.append((site, block, plot_no, variety, str(area), row_no))
        if len(plots) > MAX_ROWS:
            raise TrialImportError(f"数据超过 {MAX_ROWS} 行，请拆分后再上传。")

    if not plots:
        raise TrialImportError("文件没有有效数据行。")

    # Every block of one site must sow the same set of varieties, one plot each.
    for site, blocks in site_blocks.items():
        reference_block = next(iter(blocks))
        reference_varieties = set(blocks[reference_block])
        for block, varieties in blocks.items():
            varieties_set = set(varieties)
            if varieties_set != reference_varieties:
                missing = sorted(reference_varieties - varieties_set)
                extra = sorted(varieties_set - reference_varieties)
                details = []
                if missing:
                    details.append("缺少品种 " + "、".join(missing))
                if extra:
                    details.append("多出品种 " + "、".join(extra))
                raise TrialImportError(
                    f"试点“{site}”区组“{block}”的品种与区组“{reference_block}”"
                    "不一致：同一试点各区组必须包含完全相同的品种，每种各一个小区。"
                    + ("（" + "；".join(details) + "）" if details else "")
                )

    sites = tuple(sorted(site_blocks))
    site_varieties = {
        site: tuple(sorted(next(iter(blocks.values()))))
        for site, blocks in site_blocks.items()
    }
    return ParsedLayout(
        plots=tuple(plots),
        sites=sites,
        blocks=tuple(block_order),
        varieties=tuple(sorted(all_varieties)),
        site_varieties=site_varieties,
    )
