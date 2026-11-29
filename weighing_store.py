"""SQLite persistence for plot weighing batches and yield summaries.

The write path is deliberately narrow: submitting, correcting or withdrawing
one plot's weight only reads the weighing details of that plot's block.
Block-level aggregates (``block_yields``) and site-level summaries
(``yield_summary``) are materialised tables updated inside the same
transaction, so downloads always read committed summary data and a failed
save leaves both the weights and the summaries at their previous state.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterator

from weighing import (
    PlotRecord,
    YIELD_QUANT,
    ROUND_HALF_UP,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS weigh_batches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    plot_count  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS weigh_plots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    INTEGER NOT NULL REFERENCES weigh_batches(id) ON DELETE CASCADE,
    site        TEXT NOT NULL,
    block       TEXT NOT NULL,
    plot_no     INTEGER NOT NULL,
    variety     TEXT NOT NULL,
    area        TEXT NOT NULL,
    row_no      INTEGER NOT NULL,
    UNIQUE (batch_id, plot_no)
);

CREATE TABLE IF NOT EXISTS weigh_records (
    plot_id     INTEGER PRIMARY KEY REFERENCES weigh_plots(id) ON DELETE CASCADE,
    net_weight  TEXT NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS block_state (
    batch_id    INTEGER NOT NULL REFERENCES weigh_batches(id) ON DELETE CASCADE,
    site        TEXT NOT NULL,
    block       TEXT NOT NULL,
    complete    INTEGER NOT NULL CHECK (complete IN (0, 1)),
    PRIMARY KEY (batch_id, site, block)
);

CREATE TABLE IF NOT EXISTS block_yields (
    batch_id     INTEGER NOT NULL REFERENCES weigh_batches(id) ON DELETE CASCADE,
    site         TEXT NOT NULL,
    block        TEXT NOT NULL,
    variety      TEXT NOT NULL,
    total_weight TEXT NOT NULL,
    total_area   TEXT NOT NULL,
    PRIMARY KEY (batch_id, site, block, variety)
);

CREATE TABLE IF NOT EXISTS yield_summary (
    batch_id        INTEGER NOT NULL REFERENCES weigh_batches(id) ON DELETE CASCADE,
    site            TEXT NOT NULL,
    variety         TEXT NOT NULL,
    complete_blocks INTEGER NOT NULL,
    total_weight    TEXT NOT NULL,
    total_area      TEXT NOT NULL,
    yield_value     TEXT NOT NULL,
    PRIMARY KEY (batch_id, site, variety)
);

CREATE INDEX IF NOT EXISTS weigh_plots_batch ON weigh_plots(batch_id);
CREATE INDEX IF NOT EXISTS block_state_batch ON block_state(batch_id);
CREATE INDEX IF NOT EXISTS block_yields_batch ON block_yields(batch_id);
CREATE INDEX IF NOT EXISTS yield_summary_batch ON yield_summary(batch_id);
"""


class WeighingError(RuntimeError):
    """Raised when a weighing request cannot be applied."""


@dataclass(frozen=True)
class WeighBatch:
    id: int
    name: str
    created_at: str
    plot_count: int
    plots: tuple[PlotRecord, ...]

    @property
    def sites(self) -> tuple[str, ...]:
        return tuple(sorted({plot.site for plot in self.plots}))


def _to_decimal(value: str) -> Decimal:
    try:
        return Decimal(value)
    except InvalidOperation as exc:  # pragma: no cover - defensive only
        raise WeighingError(f"数据库中的数值“{value}”无法解析。") from exc


class WeighingStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Test seam: when set, called with the open connection right before a
        # yield-summary insert, allowing failure-injection tests to prove the
        # surrounding transaction rolls back. Production code leaves it None.
        self.before_summary_insert = None
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_mode = WAL")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------ reads

    def list_batches(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT b.id, b.name, b.created_at, b.plot_count,
                       (SELECT COUNT(*) FROM weigh_plots p
                         WHERE p.batch_id = b.id) AS plot_total,
                       (SELECT COUNT(*) FROM weigh_records r
                         JOIN weigh_plots p ON p.id = r.plot_id
                         WHERE p.batch_id = b.id) AS weighed_count,
                       (SELECT COUNT(DISTINCT site) FROM yield_summary y
                         WHERE y.batch_id = b.id) AS summary_sites
                  FROM weigh_batches b
                 ORDER BY b.id DESC
                """
            ).fetchall()

    def batch_exists(self, batch_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM weigh_batches WHERE id = ?", (batch_id,)
            ).fetchone()
        return row is not None

    def load_batch(self, batch_id: int) -> WeighBatch | None:
        with self._connect() as conn:
            batch_row = conn.execute(
                "SELECT id, name, created_at, plot_count "
                "FROM weigh_batches WHERE id = ?",
                (batch_id,),
            ).fetchone()
            if batch_row is None:
                return None
            plot_rows = conn.execute(
                """
                SELECT p.id, p.site, p.block, p.plot_no, p.variety, p.area,
                       r.net_weight
                  FROM weigh_plots p
                  LEFT JOIN weigh_records r ON r.plot_id = p.id
                 WHERE p.batch_id = ?
                 ORDER BY p.site, p.block, p.plot_no
                """,
                (batch_id,),
            ).fetchall()

        plots = tuple(
            PlotRecord(
                plot_id=row["id"],
                site=row["site"],
                block=row["block"],
                plot_no=row["plot_no"],
                variety=row["variety"],
                area=_to_decimal(row["area"]),
                net_weight=(
                    _to_decimal(row["net_weight"])
                    if row["net_weight"] is not None
                    else None
                ),
            )
            for row in plot_rows
        )
        return WeighBatch(
            id=batch_row["id"],
            name=batch_row["name"],
            created_at=batch_row["created_at"],
            plot_count=batch_row["plot_count"],
            plots=plots,
        )

    def get_plot(self, batch_id: int, plot_id: int) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT id, batch_id, site, block, plot_no, variety, area "
                "FROM weigh_plots WHERE id = ? AND batch_id = ?",
                (plot_id, batch_id),
            ).fetchone()

    def yield_summary_rows(self, batch_id: int) -> list[sqlite3.Row]:
        """Committed summary data backing the downloadable CSV."""

        with self._connect() as conn:
            return conn.execute(
                "SELECT site, variety, complete_blocks, total_weight, "
                "total_area, yield_value FROM yield_summary "
                "WHERE batch_id = ? ORDER BY site, variety",
                (batch_id,),
            ).fetchall()

    # ----------------------------------------------------------------- writes

    def create_batch(
        self, name: str, plots: tuple[tuple[str, str, int, str, str, int], ...]
    ) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO weigh_batches (name, plot_count) VALUES (?, ?)",
                (name, len(plots)),
            )
            batch_id = int(cursor.lastrowid)
            conn.executemany(
                "INSERT INTO weigh_plots "
                "(batch_id, site, block, plot_no, variety, area, row_no) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (batch_id, site, block, plot_no, variety, area, row_no)
                    for site, block, plot_no, variety, area, row_no in plots
                ],
            )
            blocks = sorted({(site, block) for site, block, *_ in plots})
            conn.executemany(
                "INSERT INTO block_state (batch_id, site, block, complete) "
                "VALUES (?, ?, ?, 0)",
                [(batch_id, site, block) for site, block in blocks],
            )
        return batch_id

    def delete_batch(self, batch_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM weigh_batches WHERE id = ?", (batch_id,))

    def save_weight(self, batch_id: int, plot_id: int, weight: Decimal) -> None:
        """Insert or replace one plot's weight and refresh its block + site."""

        with self._connect() as conn:
            self._refresh_block(
                conn,
                batch_id,
                plot_id,
                "UPSERT",
                str(weight),
            )

    def withdraw_weight(self, batch_id: int, plot_id: int) -> None:
        """Remove one plot's weight and refresh its block + site."""

        with self._connect() as conn:
            self._refresh_block(conn, batch_id, plot_id, "DELETE", None)

    # --------------------------------------------------------- internal write

    def _refresh_block(
        self,
        conn: sqlite3.Connection,
        batch_id: int,
        plot_id: int,
        mode: str,
        weight_text: str | None,
    ) -> None:
        # Serialise concurrent writers of the same batch; SQLite still queues
        # other writers, and every writer recomputes from committed rows.
        conn.execute("SELECT id FROM weigh_batches WHERE id = ?", (batch_id,))
        plot_row = conn.execute(
            "SELECT id, site, block FROM weigh_plots "
            "WHERE id = ? AND batch_id = ?",
            (plot_id, batch_id),
        ).fetchone()
        if plot_row is None:
            raise WeighingError("小区不存在或不属于当前称重批次，操作未生效。")
        site = plot_row["site"]
        block = plot_row["block"]

        if mode == "UPSERT":
            conn.execute(
                "INSERT INTO weigh_records (plot_id, net_weight, updated_at) "
                "VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(plot_id) DO UPDATE SET net_weight = excluded.net_weight, "
                "updated_at = datetime('now')",
                (plot_id, weight_text),
            )
        elif mode == "DELETE":
            conn.execute(
                "DELETE FROM weigh_records WHERE plot_id = ?", (plot_id,)
            )
        else:  # pragma: no cover - programming error, never user-facing
            raise WeighingError(f"未知称重操作：{mode}")

        # Only this block's weighing details are read to rebuild its state.
        block_plots = conn.execute(
            """
            SELECT p.id, p.variety, p.area, r.net_weight
              FROM weigh_plots p
              LEFT JOIN weigh_records r ON r.plot_id = p.id
             WHERE p.batch_id = ? AND p.site = ? AND p.block = ?
             ORDER BY p.plot_no
            """,
            (batch_id, site, block),
        ).fetchall()
        weighed_rows = [row for row in block_plots if row["net_weight"] is not None]
        complete = len(weighed_rows) == len(block_plots)

        conn.execute(
            "UPDATE block_state SET complete = ? "
            "WHERE batch_id = ? AND site = ? AND block = ?",
            (1 if complete else 0, batch_id, site, block),
        )
        conn.execute(
            "DELETE FROM block_yields "
            "WHERE batch_id = ? AND site = ? AND block = ?",
            (batch_id, site, block),
        )
        if complete:
            per_variety: dict[str, list[Decimal]] = {}
            for row in weighed_rows:
                bucket = per_variety.setdefault(
                    row["variety"], [Decimal(0), Decimal(0)]
                )
                bucket[0] += _to_decimal(row["net_weight"])
                bucket[1] += _to_decimal(row["area"])
            conn.executemany(
                "INSERT INTO block_yields "
                "(batch_id, site, block, variety, total_weight, total_area) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        batch_id,
                        site,
                        block,
                        variety,
                        str(totals[0]),
                        str(totals[1]),
                    )
                    for variety, totals in sorted(per_variety.items())
                ],
            )

        # Site summary is rebuilt purely from materialised complete blocks,
        # accumulating Decimal values per variety (no floating-point math).
        conn.execute(
            "DELETE FROM yield_summary WHERE batch_id = ? AND site = ?",
            (batch_id, site),
        )
        detail_rows = conn.execute(
            "SELECT variety, total_weight, total_area FROM block_yields "
            "WHERE batch_id = ? AND site = ? ORDER BY variety, block",
            (batch_id, site),
        ).fetchall()
        per_variety: dict[str, list[Decimal]] = {}
        for row in detail_rows:
            bucket = per_variety.setdefault(
                row["variety"], [Decimal(0), Decimal(0), 0]
            )
            bucket[0] += _to_decimal(row["total_weight"])
            bucket[1] += _to_decimal(row["total_area"])
            bucket[2] += 1

        for variety in sorted(per_variety):
            total_weight, total_area, block_count = per_variety[variety]
            if total_area <= 0:
                raise WeighingError(
                    f"试点“{site}”品种“{variety}”的汇总面积为 0，无法计算亩产。"
                )
            yield_value = (total_weight / total_area).quantize(
                YIELD_QUANT, rounding=ROUND_HALF_UP
            )
            if self.before_summary_insert is not None:
                self.before_summary_insert(conn)
            conn.execute(
                "INSERT INTO yield_summary "
                "(batch_id, site, variety, complete_blocks, total_weight, "
                " total_area, yield_value) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    batch_id,
                    site,
                    variety,
                    block_count,
                    str(total_weight),
                    str(total_area),
                    str(yield_value),
                ),
            )
