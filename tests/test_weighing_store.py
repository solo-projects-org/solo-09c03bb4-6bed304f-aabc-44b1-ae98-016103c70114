"""Tests for the weighing SQLite store: summaries, rollback and concurrency."""

import threading
from decimal import Decimal

import pytest

from weighing_store import WeighingError, WeighingStore

LAYOUT = (
    ("济南", "1", 101, "济麦22", "1.25", 2),
    ("济南", "1", 102, "山农28", "1.20", 3),
    ("济南", "2", 103, "济麦22", "1.25", 4),
    ("济南", "2", 104, "山农28", "1.20", 5),
    ("德州", "1", 201, "济麦22", "1.10", 6),
    ("德州", "1", 202, "山农28", "1.15", 7),
)


@pytest.fixture()
def store(tmp_path):
    return WeighingStore(tmp_path / "weigh.sqlite3")


@pytest.fixture()
def batch_id(store):
    return store.create_batch("trial", LAYOUT)


def plot_id(store, batch_id, plot_no):
    batch = store.load_batch(batch_id)
    return next(p.plot_id for p in batch.plots if p.plot_no == plot_no)


def weigh_block(store, batch_id, plot_nos, weights):
    for plot_no, weight in zip(plot_nos, weights):
        store.save_weight(batch_id, plot_id(store, batch_id, plot_no), Decimal(str(weight)))


def test_no_summary_until_a_block_is_complete(store, batch_id):
    store.save_weight(batch_id, plot_id(store, batch_id, 101), Decimal("100"))
    assert store.yield_summary_rows(batch_id) == []
    batch = store.load_batch(batch_id)
    aggs = {a.block: a for a in block_aggs_of(batch.plots) if a.site == "济南"}
    assert aggs["1"].complete is False


def block_aggs_of(plots):
    from weighing import block_aggregates

    return block_aggregates(plots)


def test_complete_block_creates_site_summary_with_3dp_yield(store, batch_id):
    weigh_block(store, batch_id, (101, 102), (100, 90))
    rows = store.yield_summary_rows(batch_id)
    assert {r["site"] for r in rows} == {"济南"}
    by_variety = {r["variety"]: r for r in rows}
    # 100 / 1.25 = 80 ; 90 / 1.20 = 75
    assert by_variety["济麦22"]["yield_value"] == "80.000"
    assert by_variety["山农28"]["yield_value"] == "75.000"
    assert all(r["complete_blocks"] == 1 for r in rows)


def test_second_complete_block_recomputes_site_totals(store, batch_id):
    weigh_block(store, batch_id, (101, 102), (100, 90))
    weigh_block(store, batch_id, (103, 104), (110, 102))
    rows = {r["variety"]: r for r in store.yield_summary_rows(batch_id)}
    # 济麦22: 210 / 2.50 = 84 ; 山农28: 192 / 2.40 = 80
    assert rows["济麦22"]["yield_value"] == "84.000"
    assert rows["山农28"]["yield_value"] == "80.000"
    assert all(r["complete_blocks"] == 2 for r in rows.values())
    assert rows["济麦22"]["total_weight"] == "210"


def test_withdraw_drops_block_and_then_whole_site(store, batch_id):
    weigh_block(store, batch_id, (101, 102), (100, 90))
    weigh_block(store, batch_id, (103, 104), (110, 102))
    # withdraw one plot of block 2 -> block 2 no longer complete
    store.withdraw_weight(batch_id, plot_id(store, batch_id, 103))
    rows = {r["variety"]: r for r in store.yield_summary_rows(batch_id)}
    assert all(r["complete_blocks"] == 1 for r in rows.values())
    assert rows["济麦22"]["total_weight"] == "100"
    # withdraw a plot of the remaining complete block 1 -> site loses summary
    store.withdraw_weight(batch_id, plot_id(store, batch_id, 101))
    assert store.yield_summary_rows(batch_id) == []
    # the record row really disappeared
    batch = store.load_batch(batch_id)
    plot_101 = next(p for p in batch.plots if p.plot_no == 101)
    assert plot_101.net_weight is None


def test_correction_keeps_single_record_and_updates_summary(store, batch_id):
    weigh_block(store, batch_id, (101, 102), (100, 90))
    store.save_weight(batch_id, plot_id(store, batch_id, 101), Decimal("125"))
    rows = {r["variety"]: r for r in store.yield_summary_rows(batch_id)}
    # 125 / 1.25 = 100
    assert rows["济麦22"]["yield_value"] == "100.000"
    # still exactly one weight row for that plot
    import sqlite3

    with sqlite3.connect(store.path) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM weigh_records r JOIN weigh_plots p ON p.id = r.plot_id "
            "WHERE p.batch_id = ? AND p.plot_no = 101",
            (batch_id,),
        ).fetchone()[0]
    assert count == 1


def test_other_site_summaries_are_touched_only_for_affected_site(store, batch_id):
    weigh_block(store, batch_id, (201, 202), (88, 92))  # 德州 complete
    dezhou_before = store.yield_summary_rows(batch_id)
    weigh_block(store, batch_id, (101, 102), (100, 90))  # 济南 complete
    dezhou_after = [
        row for row in store.yield_summary_rows(batch_id) if row["site"] == "德州"
    ]
    assert [tuple(row) for row in dezhou_after] == [
        tuple(row) for row in dezhou_before
    ]


def test_unknown_plot_is_rejected(store, batch_id):
    with pytest.raises(WeighingError):
        store.save_weight(batch_id, 99999, Decimal("1"))
    with pytest.raises(WeighingError):
        store.withdraw_weight(batch_id, 99999)


def test_save_failure_keeps_previous_weight_and_summary(store, batch_id):
    weigh_block(store, batch_id, (101, 102), (100, 90))
    before = store.yield_summary_rows(batch_id)

    class Boom(Exception):
        pass

    def fail_hook(conn):
        raise Boom("simulated summary write failure")

    store.before_summary_insert = fail_hook
    with pytest.raises(Boom):
        store.save_weight(batch_id, plot_id(store, batch_id, 103), Decimal("70"))

    # rollback left weights and summaries at the previous committed state
    after = store.yield_summary_rows(batch_id)
    assert [tuple(r) for r in after] == [tuple(r) for r in before]
    batch = store.load_batch(batch_id)
    plot_103 = next(p for p in batch.plots if p.plot_no == 103)
    assert plot_103.net_weight is None


def test_concurrent_writers_all_commit_and_summary_matches_details(store, batch_id):
    plot_nos = [101, 102, 103, 104, 201, 202]
    errors: list[Exception] = []

    def worker(plot_no, weight):
        try:
            store.save_weight(
                batch_id, plot_id(store, batch_id, plot_no), Decimal(str(weight))
            )
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(no, 50 + idx))
        for idx, no in enumerate(plot_nos)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    batch = store.load_batch(batch_id)
    assert all(plot.weighed for plot in batch.plots)

    # independently recompute the expected yields from raw plot details
    from weighing import compute_yields

    expected = {
        (r.site, r.variety): r.yield_value for r in compute_yields(list(batch.plots))
    }
    committed = {
        (r["site"], r["variety"]): Decimal(r["yield_value"])
        for r in store.yield_summary_rows(batch_id)
    }
    assert committed == expected
    assert set(committed) == {
        ("济南", "济麦22"), ("济南", "山农28"),
        ("德州", "济麦22"), ("德州", "山农28"),
    }


def test_persistence_survives_new_store_instance(tmp_path):
    db = tmp_path / "shared.sqlite3"
    first = WeighingStore(db)
    batch_id = first.create_batch("b", LAYOUT)
    weigh_block(first, batch_id, (101, 102), (100, 90))

    second = WeighingStore(db)
    batch = second.load_batch(batch_id)
    assert batch.plot_count == 6
    rows = second.yield_summary_rows(batch_id)
    assert {r["variety"] for r in rows} == {"济麦22", "山农28"}
    second.delete_batch(batch_id)
    assert second.list_batches() == []
