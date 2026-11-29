"""End-to-end tests for the plot weighing web workflow."""

import io
import re

import pytest

from app import create_app


@pytest.fixture()
def app(tmp_path):
    return create_app(database_path=tmp_path / "trials.sqlite3", testing=True)


@pytest.fixture()
def client(app):
    return app.test_client()


def csrf(client, path="/weighing"):
    response = client.get(path)
    match = re.search(rb'name="_csrf" value="([^"]+)"', response.data)
    assert match, "page must include a CSRF token"
    return match.group(1).decode()


def load_demo(client):
    token = csrf(client)
    response = client.post(
        "/weighing/samples/plot_weighing_demo.csv/load",
        data={"_csrf": token},
        follow_redirects=False,
    )
    assert response.status_code == 302
    return int(response.headers["Location"].rstrip("/").split("/")[-1])


def plot_form_ids(client, batch_id):
    body = client.get(f"/weighing/batch/{batch_id}").data.decode()
    return sorted({int(value) for value in re.findall(r"/plot/(\d+)/weight", body)})


def plot_id_by_no(client, batch_id, plot_no):
    """Map a layout plot number (unique within the batch) to its row id.

    The missing-plots table also shows plot numbers without actions, so the
    lookup anchors on the action form that lives in the same weighing row.
    """

    body = client.get(f"/weighing/batch/{batch_id}").data.decode()
    match = re.search(
        rf'<td class="num">{plot_no}</td>(?:(?!</tr>).)*?/plot/(\d+)/weight',
        body,
        flags=re.S,
    )
    assert match, f"plot number {plot_no} not found in a weighing row"
    return int(match.group(1))


def ids_for(client, batch_id, plot_nos):
    return [plot_id_by_no(client, batch_id, no) for no in plot_nos]


def save(client, batch_id, plot_id, weight):
    token = csrf(client, f"/weighing/batch/{batch_id}")
    return client.post(
        f"/weighing/batch/{batch_id}/plot/{plot_id}/weight",
        data={"_csrf": token, "action": "save", "net_weight": str(weight)},
        follow_redirects=True,
    )


def withdraw(client, batch_id, plot_id):
    token = csrf(client, f"/weighing/batch/{batch_id}")
    return client.post(
        f"/weighing/batch/{batch_id}/plot/{plot_id}/weight",
        data={"_csrf": token, "action": "withdraw"},
        follow_redirects=True,
    )


def test_index_links_and_sample_listed(client):
    body = client.get("/").data.decode()
    assert "/weighing" in body
    page = client.get("/weighing").data.decode()
    assert "plot_weighing_demo.csv" in page
    assert "实收面积" in page


def test_demo_load_lists_all_layout_columns(client):
    batch_id = load_demo(client)
    body = client.get(f"/weighing/batch/{batch_id}").data.decode()
    for token in ("济南", "德州", "101", "106", "206", "济麦22", "山农28", "鲁原502"):
        assert token in body
    # every plot is missing before weighing
    assert "缺称 12 个" in body
    assert body.count("缺称") >= 12


def test_upload_rejects_non_positive_area(client):
    token = csrf(client)
    raw = (
        "试点,区组,小区号,品种,实收面积（亩）\n"
        "济南,1,1,A,0\n济南,1,2,B,1\n"
    ).encode()
    response = client.post(
        "/weighing/upload",
        data={"_csrf": token, "file": (io.BytesIO(raw), "layout.csv")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "大于 0" in response.data.decode()
    assert client.get("/weighing").data.decode().count("打开") == 0


def test_upload_rejects_duplicate_plot_number(client):
    token = csrf(client)
    raw = (
        "试点,区组,小区号,品种,实收面积（亩）\n"
        "济南,1,1,A,1\n济南,1,2,B,1\n济南,2,1,A,1\n"
    ).encode()
    response = client.post(
        "/weighing/upload",
        data={"_csrf": token, "file": (io.BytesIO(raw), "layout.csv")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "小区号" in response.data.decode()


def test_no_download_before_any_complete_block(client):
    batch_id = load_demo(client)
    plot_101 = plot_id_by_no(client, batch_id, 101)
    save(client, batch_id, plot_101, 100)  # one plot of block 1 only
    response = client.get(f"/weighing/batch/{batch_id}/yield.csv",
                          follow_redirects=True)
    assert "暂无可下载的亩产" in response.data.decode()


def test_complete_block_enables_download_with_importable_csv(client):
    batch_id = load_demo(client)
    # 济南 block 1: plots 101/102/103
    for plot_id, weight in zip(
        ids_for(client, batch_id, (101, 102, 103)), (100, 96, 117)
    ):
        save(client, batch_id, plot_id, weight)

    detail = client.get(f"/weighing/batch/{batch_id}").data.decode()
    assert "完整" in detail
    response = client.get(f"/weighing/batch/{batch_id}/yield.csv")
    assert response.status_code == 200
    assert "attachment" in response.headers["Content-Disposition"]
    text = response.data.decode("utf-8-sig")
    lines = text.strip().splitlines()
    assert lines[0] == "试点,品种,亩产"
    # only 济南 rows (3 varieties); 德州 still has no complete block
    assert len(lines) == 4
    body = "\n".join(lines)
    # 100/1.25=80 ; 96/1.20=80 ; 117/1.30=90
    assert "济南,济麦22,80.000" in body
    assert "济南,山农28,80.000" in body
    assert "济南,鲁原502,90.000" in body
    assert "德州" not in body

    # the downloaded CSV must import into the ordering page without changes
    token = csrf(client, "/")
    uploaded = client.post(
        "/upload",
        data={
            "_csrf": token,
            "file": (io.BytesIO(response.data), "yield_summary_batch_%d.csv" % batch_id),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert uploaded.status_code == 200
    assert "已导入 3 行" in uploaded.data.decode()


def test_zero_weight_is_accepted_and_counts_as_weighed(client):
    batch_id = load_demo(client)
    plot_101 = plot_id_by_no(client, batch_id, 101)
    page = save(client, batch_id, plot_101, 0)
    assert "净重 0 千克" in page.data.decode()
    detail = client.get(f"/weighing/batch/{batch_id}").data.decode()
    assert "缺称 11 个" in detail


def test_negative_and_text_weights_are_rejected(client):
    batch_id = load_demo(client)
    plot_101 = plot_id_by_no(client, batch_id, 101)
    for bad in ("-1", "abc"):
        token = csrf(client, f"/weighing/batch/{batch_id}")
        response = client.post(
            f"/weighing/batch/{batch_id}/plot/{plot_101}/weight",
            data={"_csrf": token, "action": "save", "net_weight": bad},
            follow_redirects=True,
        )
        assert "净重" in response.data.decode()
    # nothing was saved
    detail = client.get(f"/weighing/batch/{batch_id}").data.decode()
    assert "缺称 12 个" in detail


def test_correction_and_withdrawal_update_summary_and_download(client):
    batch_id = load_demo(client)
    for plot_id, weight in zip(
        ids_for(client, batch_id, (101, 102, 103)), (100, 96, 117)
    ):
        save(client, batch_id, plot_id, weight)

    plot_101 = plot_id_by_no(client, batch_id, 101)
    plot_102 = plot_id_by_no(client, batch_id, 102)
    # correct 101 from 100 -> 125: yield becomes 100.000
    save(client, batch_id, plot_101, 125)
    text = client.get(f"/weighing/batch/{batch_id}/yield.csv").data.decode("utf-8-sig")
    assert "济南,济麦22,100.000" in text

    # withdraw plot 102 -> block 1 incomplete -> whole site removed from download
    page = withdraw(client, batch_id, plot_102)
    assert "已撤回" in page.data.decode()
    redirected = client.get(f"/weighing/batch/{batch_id}/yield.csv",
                            follow_redirects=True)
    assert "暂无可下载的亩产" in redirected.data.decode()
    detail = client.get(f"/weighing/batch/{batch_id}").data.decode()
    assert "缺 1 称" in detail


def test_second_site_appears_after_its_own_block_completes(client):
    batch_id = load_demo(client)
    # complete 济南 block 1 (plots 101/102/103)
    for plot_id, weight in zip(
        ids_for(client, batch_id, (101, 102, 103)), (100, 96, 117)
    ):
        save(client, batch_id, plot_id, weight)
    text = client.get(f"/weighing/batch/{batch_id}/yield.csv").data.decode("utf-8-sig")
    assert "德州" not in text
    # complete 德州 block 1: plots 201/202/203
    for plot_id, weight in zip(
        ids_for(client, batch_id, (201, 202, 203)), (88, 92, 84)
    ):
        save(client, batch_id, plot_id, weight)
    text = client.get(f"/weighing/batch/{batch_id}/yield.csv").data.decode("utf-8-sig")
    assert "济南" in text and "德州" in text


def test_withdraw_unknown_plot_flashes_error_without_corruption(client, app):
    batch_id = load_demo(client)
    token = csrf(client, f"/weighing/batch/{batch_id}")
    response = client.post(
        f"/weighing/batch/{batch_id}/plot/99999/weight",
        data={"_csrf": token, "action": "withdraw"},
        follow_redirects=True,
    )
    assert "操作未生效" in response.data.decode()
    store = app.extensions["weighing_store"]
    assert len(store.load_batch(batch_id).plots) == 12


def test_csrf_required_for_weighing_posts(client):
    batch_id = load_demo(client)
    response = client.post(
        f"/weighing/batch/{batch_id}/plot/1/weight",
        data={"action": "save", "net_weight": "10"},
    )
    assert response.status_code == 400


def test_unknown_batch_404(client):
    assert client.get("/weighing/batch/999").status_code == 404
    assert client.get("/weighing/batch/999/yield.csv").status_code == 404


def test_delete_batch(client, app):
    batch_id = load_demo(client)
    token = csrf(client, f"/weighing/batch/{batch_id}")
    client.post(f"/weighing/batch/{batch_id}/delete", data={"_csrf": token})
    assert client.get(f"/weighing/batch/{batch_id}").status_code == 404
    assert app.extensions["weighing_store"].list_batches() == []
