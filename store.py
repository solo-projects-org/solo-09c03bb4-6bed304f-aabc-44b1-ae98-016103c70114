"""SQLite persistence for trial datasets and their invalidation state."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterator

from analysis import Plot

SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    year         TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    row_count    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS plots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id  INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
    site        TEXT NOT NULL,
    variety     TEXT NOT NULL,
    yield_value TEXT NOT NULL,
    row_no      INTEGER NOT NULL,
    UNIQUE (dataset_id, site, variety)
);

CREATE TABLE IF NOT EXISTS site_state (
    dataset_id       INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
    site             TEXT NOT NULL,
    invalidated      INTEGER NOT NULL DEFAULT 0 CHECK (invalidated IN (0, 1)),
    invalidated_at   TEXT,
    PRIMARY KEY (dataset_id, site)
);

CREATE INDEX IF NOT EXISTS plots_by_dataset ON plots(dataset_id);
"""


@dataclass(frozen=True)
class Dataset:
    id: int
    name: str
    year: str | None
    created_at: str
    row_count: int
    invalidated_sites: tuple[str, ...]
    plots: tuple[Plot, ...]


def default_database_path() -> Path:
    return Path(os.environ.get("TRIAL_DB", Path(__file__).with_name("trials.sqlite3")))


class TrialStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else default_database_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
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

    def list_datasets(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT d.id, d.name, d.year, d.created_at, d.row_count,
                       (SELECT COUNT(*) FROM site_state s
                         WHERE s.dataset_id = d.id AND s.invalidated = 1)
                         AS invalidated_count
                  FROM datasets d
                 ORDER BY d.id DESC
                """
            ).fetchall()

    def find_dataset(self, name: str, year: str | None) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT id, name, year FROM datasets "
                "WHERE name = ? AND COALESCE(year, '') = COALESCE(?, '') "
                "ORDER BY id DESC LIMIT 1",
                (name, year),
            ).fetchone()

    def dataset_exists(self, dataset_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM datasets WHERE id = ?", (dataset_id,)
            ).fetchone()
        return row is not None

    def load_dataset(self, dataset_id: int) -> Dataset | None:
        with self._connect() as conn:
            dataset_row = conn.execute(
                "SELECT id, name, year, created_at, row_count FROM datasets WHERE id = ?",
                (dataset_id,),
            ).fetchone()
            if dataset_row is None:
                return None
            plot_rows = conn.execute(
                "SELECT site, variety, yield_value, row_no FROM plots "
                "WHERE dataset_id = ? ORDER BY row_no, id",
                (dataset_id,),
            ).fetchall()
            state_rows = conn.execute(
                "SELECT site FROM site_state WHERE dataset_id = ? AND invalidated = 1 "
                "ORDER BY site",
                (dataset_id,),
            ).fetchall()

        plots: list[Plot] = []
        for row in plot_rows:
            try:
                value = Decimal(row["yield_value"])
            except InvalidOperation:
                continue
            plots.append(
                Plot(
                    site=row["site"],
                    variety=row["variety"],
                    yield_value=value,
                    row_no=row["row_no"],
                )
            )
        return Dataset(
            id=dataset_row["id"],
            name=dataset_row["name"],
            year=dataset_row["year"],
            created_at=dataset_row["created_at"],
            row_count=dataset_row["row_count"],
            invalidated_sites=tuple(row["site"] for row in state_rows),
            plots=tuple(plots),
        )

    def site_states(self, dataset_id: int) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT site, invalidated, invalidated_at FROM site_state "
                "WHERE dataset_id = ? ORDER BY site",
                (dataset_id,),
            ).fetchall()

    # ----------------------------------------------------------------- writes

    def create_dataset(
        self,
        name: str,
        year: str | None,
        plots: tuple[tuple[str, str, str, int], ...],
    ) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO datasets (name, year, row_count) VALUES (?, ?, ?)",
                (name, year, len(plots)),
            )
            dataset_id = int(cursor.lastrowid)
            conn.executemany(
                "INSERT INTO plots (dataset_id, site, variety, yield_value, row_no) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (dataset_id, site, variety, yield_value, row_no)
                    for site, variety, yield_value, row_no in plots
                ],
            )
            sites = sorted({site for site, _, _, _ in plots})
            conn.executemany(
                "INSERT INTO site_state (dataset_id, site, invalidated) VALUES (?, ?, 0)",
                [(dataset_id, site) for site in sites],
            )
        return dataset_id

    def delete_dataset(self, dataset_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM datasets WHERE id = ?", (dataset_id,))

    def set_site_invalidated(
        self, dataset_id: int, site: str, invalidated: bool
    ) -> None:
        """Flip one site's state; raises SiteStateError if it cannot be applied."""

        state = 1 if invalidated else 0
        with self._connect() as conn:
            # A conditional UPDATE is the concurrency guard: two reviewers
            # flipping the same site cannot both believe they changed it.
            for _ in range(3):
                cursor = conn.execute(
                    "UPDATE site_state SET invalidated = ?, "
                    "invalidated_at = CASE WHEN ? = 1 THEN datetime('now') ELSE NULL END "
                    "WHERE dataset_id = ? AND site = ? AND invalidated != ?",
                    (state, state, dataset_id, site, state),
                )
                if cursor.rowcount:
                    return
                current = conn.execute(
                    "SELECT invalidated FROM site_state WHERE dataset_id = ? AND site = ?",
                    (dataset_id, site),
                ).fetchone()
                if current is None:
                    user_sites = conn.execute(
                        "SELECT 1 FROM plots WHERE dataset_id = ? AND site = ? LIMIT 1",
                        (dataset_id, site),
                    ).fetchone()
                    if user_sites is None:
                        raise SiteStateError(f"试点“{site}”不属于当前区试数据。")
                    raise SiteStateError(
                        f"试点“{site}”的状态行缺失，无法更新。请重新导入该区试数据。"
                    )
                if bool(current["invalidated"]) == invalidated:
                    return  # already in the requested state; idempotent success
            raise SiteStateError(f"试点“{site}”的状态被并发修改，未能确认更新，请重试。")


class SiteStateError(RuntimeError):
    """Raised when a site invalidation request cannot be applied."""
