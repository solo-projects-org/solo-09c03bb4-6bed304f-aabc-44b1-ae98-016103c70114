"""End-to-end tests through the Flask test client."""

import io
import re

import pytest

from app import create_app
from store import TrialStore


@pytest.fixture()
def app(tmp_path):
    return create_app(database_path=tmp_path / "trials.sqlite3", testing=True)


@pytest.fixture()
def client(app):
    return app.test_client()


def csrf(client, path="/"):
    response = client.get(path)
    match = re.search(rb'name="_csrf" value="([^"]+)"', response.data)
    assert match, "page must include a CSRF token"
    return match.group(1).decode()


def test_index_lists_samples(client):
    response = client.get("/")
    assert response.status_code == 200
    body = response.data.decode()
    for name in ("wheat_trial_standard.csv", "wheat_trial_multiple.csv", "wheat_trial_cycle.csv"):
        assert name in body


def test_sample_load_shows_unique_order(client):
    token = csrf(client)
    response = client.post(
        "/samples/wheat_trial_standard.csv/load",
        data={"_csrf": token},
        follow_redirects=True,
    )
    assert response.status_code == 200
    body = response.data.decode()
    assert "唯一排序" in body
    assert "新麦45" in body
    assert "良星99" in body


def test_sample_load_shows_two_orders(client):
    token = csrf(client)
    body = client.post(
        "/samples/wheat_trial_multiple.csv/load",
        data={"_csrf": token},
        follow_redirects=True,
    ).data.decode()
    assert "多种排序" in body
    assert "顺序 1" in body and "顺序 2" in body


def test_sample_load_shows_cycle_with_yields(client):
    token = csrf(client)
    body = client.post(
        "/samples/wheat_trial_cycle.csv/load",
        data={"_csrf": token},
        follow_redirects=True,
    ).data.decode()
    assert "status status-cycle" in body
    assert "冲突环" in body
    assert "山农28 → 鲁原502 → 济麦22 → 山农28" in body
    # every edge of the cycle shows each common site's two yields and its vote
    assert body.count('<article class="cycle-step">') == 3
    cycle_section = body.split('class="cycle-steps"', 1)[1].split("</section>", 1)[0]
    assert cycle_section.count("合计（3 处）") == 3
    assert cycle_section.count('<td class="num">') >= 18


def test_upload_csv(client):
    token = csrf(client)
    csv_bytes = (
        "年份,试点,品种,亩产\n2024,S1,A,100\n2024,S1,B,90\n2024,S2,A,100\n2024,S2,B,90\n"
    ).encode()
    response = client.post(
        "/upload",
        data={"_csrf": token, "file": (io.BytesIO(csv_bytes), "trial.csv")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert response.status_code == 200
    body = response.data.decode()
    assert "已导入 4 行" in body
    assert "唯一排序" in body


def test_upload_bad_csv_keeps_no_dataset(app, client):
    token = csrf(client)
    response = client.post(
        "/upload",
        data={
            "_csrf": token,
            "file": (io.BytesIO("试点,品种\nS1,A\n".encode()), "bad.csv"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "亩产" in response.data.decode()
    assert app.extensions["trial_store"].list_datasets() == []


def test_invalidate_then_restore_changes_conclusion(app, client):
    token = csrf(client)
    client.post("/samples/wheat_trial_standard.csv/load", data={"_csrf": token})
    dataset = app.extensions["trial_store"].list_datasets()[0]
    dataset_id = dataset["id"]

    detail = client.get(f"/dataset/{dataset_id}").data.decode()
    assert "唯一排序" in detail
    token = csrf(client, f"/dataset/{dataset_id}")

    client.post(
        f"/dataset/{dataset_id}/sites",
        data={"_csrf": token, "site": "济南", "action": "invalidate"},
    )
    detail = client.get(f"/dataset/{dataset_id}").data.decode()
    assert "多种排序" in detail
    assert "已作废" in detail

    token = csrf(client, f"/dataset/{dataset_id}")
    client.post(
        f"/dataset/{dataset_id}/sites",
        data={"_csrf": token, "site": "济南", "action": "restore"},
    )
    detail = client.get(f"/dataset/{dataset_id}").data.decode()
    assert "唯一排序" in detail
    assert "已作废" not in detail


def test_invalidation_removes_site_from_pair_detail(client, app):
    token = csrf(client)
    client.post("/samples/wheat_trial_cycle.csv/load", data={"_csrf": token})
    dataset_id = app.extensions["trial_store"].list_datasets()[0]["id"]
    token = csrf(client, f"/dataset/{dataset_id}")
    client.post(
        f"/dataset/{dataset_id}/sites",
        data={"_csrf": token, "site": "德州", "action": "invalidate"},
        follow_redirects=True,
    )
    detail = client.get(f"/dataset/{dataset_id}").data.decode()
    assert 'status status-multiple' in detail
    assert "无法给出排序" not in detail
    assert "多种排序" in detail
    assert "德州" in detail
    assert "已作废" in detail


def test_invalid_site_reports_failure_and_keeps_state(client, app):
    token = csrf(client)
    client.post("/samples/wheat_trial_standard.csv/load", data={"_csrf": token})
    before = app.extensions["trial_store"].list_datasets()[0]
    token = csrf(client, f"/dataset/{before['id']}")
    response = client.post(
        f"/dataset/{before['id']}/sites",
        data={"_csrf": token, "site": "不存在的试点", "action": "invalidate"},
        follow_redirects=True,
    )
    body = response.data.decode()
    assert "操作失败" in body
    assert "仍沿用原状态" in body
    after = app.extensions["trial_store"].list_datasets()[0]
    assert after["invalidated_count"] == 0
    detail = client.get(f"/dataset/{before['id']}").data.decode()
    assert "唯一排序" in detail


def test_csrf_required_for_mutation(client):
    response = client.post("/samples/wheat_trial_standard.csv/load", data={})
    assert response.status_code == 400


def test_persisted_state_survives_new_app_instance(tmp_path):
    db = tmp_path / "shared.sqlite3"
    first = create_app(database_path=db, testing=True)
    store = first.extensions["trial_store"]
    dataset_id = store.create_dataset(
        "persist", "2024", (("S1", "A", "100", 2), ("S1", "B", "90", 3))
    )
    store.set_site_invalidated(dataset_id, "S1", True)

    second = TrialStore(db)
    loaded = second.load_dataset(dataset_id)
    assert loaded.invalidated_sites == ("S1",)
    assert len(loaded.plots) == 2


def test_unknown_dataset_404(client):
    assert client.get("/dataset/999").status_code == 404


def test_delete_dataset(client, app):
    token = csrf(client)
    client.post("/samples/wheat_trial_standard.csv/load", data={"_csrf": token})
    dataset_id = app.extensions["trial_store"].list_datasets()[0]["id"]
    token = csrf(client, f"/dataset/{dataset_id}")
    client.post(f"/dataset/{dataset_id}/delete", data={"_csrf": token})
    assert app.extensions["trial_store"].list_datasets() == []
    assert client.get(f"/dataset/{dataset_id}").status_code == 404
