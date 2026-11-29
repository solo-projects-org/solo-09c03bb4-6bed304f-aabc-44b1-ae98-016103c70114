"""Flask application for checking regional wheat trial orderings."""

from __future__ import annotations

import csv
import hmac
import io
import os
import re
import secrets
from decimal import Decimal
from pathlib import Path

from flask import (
    Flask,
    Response,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)

from analysis import analyze
from csv_import import TrialImportError, parse_trial_csv
from layout_import import parse_layout_csv
from store import TrialStore, default_database_path
from weighing import (
    block_aggregates,
    compute_yields,
    missing_plots,
    validate_net_weight,
)
from weighing_store import WeighingError, WeighingStore

BASE_DIR = Path(__file__).resolve().parent
SAMPLE_DIR = BASE_DIR / "samples"
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")

STATUS_LABELS = {
    "unique": "唯一排序",
    "multiple": "多种排序",
    "cycle": "胜负成环",
}

SAMPLES = {
    "wheat_trial_standard.csv": {
        "title": "标准样例 · 唯一排序",
        "description": "7 个品种、5 个试点，全部已定胜负只允许一种顺序。作废“济南”后新麦45只剩 1 处共同试点，结论会变为多解。",
    },
    "wheat_trial_multiple.csv": {
        "title": "多解样例 · 两种顺序",
        "description": "3 个品种、4 个试点：济麦22 全胜，山农28 与鲁原502 在 4 处共同试点打成 2:2 平票，于是二者先后可互换。",
    },
    "wheat_trial_cycle.csv": {
        "title": "成环样例 · 冲突环",
        "description": "3 个品种、3 个试点，两两之间都在 3 处共同试点以 2:1 胜出，首尾相接形成环。",
    },
}

LAYOUT_SAMPLES = {
    "plot_weighing_demo.csv": {
        "title": "小区称重布置样例 · 2 试点 × 2 区组 × 3 品种",
        "description": (
            "济南、德州各 2 个区组，每个区组含济麦22、山农28、鲁原502 各 1 个小区，"
            "共 12 个小区、实收面积均大于 0。全部称齐后可下载亩产 CSV；撤回任一小区后，"
            "对应区组变不完整，撤到该试点最后一个完整区组时整试点从下载表撤下。"
        ),
    },
}


def create_app(database_path: str | Path | None = None, testing: bool = False) -> Flask:
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "local-dev-only-secret"),
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_HTTPONLY=True,
        TESTING=testing,
    )
    store = TrialStore(database_path if database_path is not None else default_database_path())
    app.extensions["trial_store"] = store
    weighing_store = WeighingStore(
        database_path if database_path is not None else default_database_path()
    )
    app.extensions["weighing_store"] = weighing_store

    @app.template_filter("yield")
    def format_yield(value: Decimal) -> str:
        if not isinstance(value, Decimal):
            value = Decimal(str(value))
        return format(value.normalize(), "f")

    @app.template_filter("status_label")
    def status_label(status: str) -> str:
        return STATUS_LABELS.get(status, status)

    @app.context_processor
    def inject_globals():
        return {
            "csrf_token": _csrf_token,
            "samples": SAMPLES,
            "layout_samples": LAYOUT_SAMPLES,
        }

    @app.before_request
    def protect_post():
        if request.method != "POST":
            return None
        expected = session.get("_csrf")
        supplied = request.form.get("_csrf", "")
        if not expected or not hmac.compare_digest(expected, supplied):
            abort(400, description="表单已过期，请返回页面刷新后重试。")
        return None

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            datasets=store.list_datasets(),
        )

    @app.post("/upload")
    def upload():
        upload_file = request.files.get("file")
        if upload_file is None or not upload_file.filename:
            flash("请选择要上传的 CSV 文件。", "error")
            return redirect(url_for("index"))

        raw = upload_file.read()
        form_year = request.form.get("year", "").strip()
        if form_year and not YEAR_RE.match(form_year):
            flash("年份应为四位数字，例如 2024。", "error")
            return redirect(url_for("index"))

        try:
            parsed = parse_trial_csv(raw)
        except TrialImportError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))

        if parsed.year and form_year and parsed.year != form_year:
            flash(
                f"文件中的年份是 {parsed.year}，与填写的 {form_year} 不一致，"
                "请确认后重新上传。",
                "error",
            )
            return redirect(url_for("index"))

        name = request.form.get("name", "").strip()
        if not name:
            name = Path(upload_file.filename).stem[:120]
        year = parsed.year or form_year or None
        existing = store.find_dataset(name, year)
        if existing is not None:
            if request.form.get("replace") != "1":
                flash(
                    f"已存在同名同年份的数据“{name}”（编号 {existing['id']}）。"
                    "如确认用新文件替换，请再次提交并勾选“替换已有数据”。",
                    "error",
                )
                return redirect(url_for("index"))
        dataset_id = store.create_dataset(
            name=name or "未命名区试",
            year=year,
            plots=parsed.plots,
        )
        if existing is not None:
            # Create-then-delete keeps the old data if the insert fails.
            store.delete_dataset(existing["id"])
            flash(f"已替换原有数据“{name}”。", "success")
        flash(
            f"已导入 {parsed.row_count} 行：{len(parsed.sites)} 个试点、"
            f"{len(parsed.varieties)} 个品种。",
            "success",
        )
        return redirect(url_for("dataset_detail", dataset_id=dataset_id))

    @app.get("/dataset/<int:dataset_id>")
    def dataset_detail(dataset_id: int):
        dataset = store.load_dataset(dataset_id)
        if dataset is None:
            abort(404)
        result = analyze(dataset.plots, dataset.invalidated_sites)
        site_states = {row["site"]: row for row in store.site_states(dataset_id)}
        return render_template(
            "dataset.html",
            dataset=dataset,
            result=result,
            site_states=site_states,
        )

    @app.post("/dataset/<int:dataset_id>/sites")
    def update_site(dataset_id: int):
        dataset = store.load_dataset(dataset_id)
        if dataset is None:
            abort(404)

        site = request.form.get("site", "").strip()
        action = request.form.get("action", "")
        if action not in ("invalidate", "restore"):
            flash("未知的试点操作，状态未改变。", "error")
            return redirect(url_for("dataset_detail", dataset_id=dataset_id))
        if not site:
            flash("未指定试点，状态未改变。", "error")
            return redirect(url_for("dataset_detail", dataset_id=dataset_id))

        before = analyze(dataset.plots, dataset.invalidated_sites)
        try:
            store.set_site_invalidated(dataset_id, site, invalidated=(action == "invalidate"))
        except Exception as exc:  # DB or state failures must not change the report
            app.logger.warning("site state update failed: %s", exc)
            flash(f"试点“{site}”操作失败，仍沿用原状态与报告。原因：{exc}", "error")
            return redirect(url_for("dataset_detail", dataset_id=dataset_id))

        updated = store.load_dataset(dataset_id)
        if updated is None:  # deleted concurrently; nothing to report
            abort(404)
        after = analyze(updated.plots, updated.invalidated_sites)
        verb = "作废" if action == "invalidate" else "恢复"
        if before.status != after.status:
            flash(
                f"试点“{site}”已{verb}：结论由“{status_label(before.status)}”"
                f"更新为“{status_label(after.status)}”。",
                "success",
            )
        else:
            flash(
                f"试点“{site}”已{verb}；结论仍为“{status_label(after.status)}”，"
                "胜负明细已按当前有效试点重算。",
                "success",
            )
        return redirect(url_for("dataset_detail", dataset_id=dataset_id))

    @app.post("/dataset/<int:dataset_id>/delete")
    def delete_dataset(dataset_id: int):
        if not store.dataset_exists(dataset_id):
            abort(404)
        store.delete_dataset(dataset_id)
        flash("区试数据已删除。", "success")
        return redirect(url_for("index"))

    @app.get("/samples/<path:filename>")
    def sample_download(filename: str):
        if filename not in SAMPLES and filename not in LAYOUT_SAMPLES:
            abort(404)
        return send_from_directory(
            SAMPLE_DIR, filename, as_attachment=True, download_name=filename
        )

    @app.post("/samples/<path:filename>/load")
    def sample_load(filename: str):
        if filename not in SAMPLES:
            abort(404)
        path = SAMPLE_DIR / filename
        try:
            parsed = parse_trial_csv(path.read_bytes())
        except (OSError, TrialImportError) as exc:
            flash(f"样例载入失败：{exc}", "error")
            return redirect(url_for("index"))
        dataset_id = store.create_dataset(
            name=f"样例：{SAMPLES[filename]['title']}",
            year=parsed.year,
            plots=parsed.plots,
        )
        flash(
            f"已载入样例：{len(parsed.sites)} 个试点、{len(parsed.varieties)} 个品种。",
            "success",
        )
        return redirect(url_for("dataset_detail", dataset_id=dataset_id))

    # ------------------------------------------------------- plot weighing

    @app.get("/weighing")
    def weighing_index():
        return render_template(
            "weighing/index.html",
            batches=weighing_store.list_batches(),
        )

    @app.post("/weighing/upload")
    def weighing_upload():
        upload_file = request.files.get("file")
        if upload_file is None or not upload_file.filename:
            flash("请选择要上传的布置 CSV 文件。", "error")
            return redirect(url_for("weighing_index"))

        raw = upload_file.read()
        try:
            layout = parse_layout_csv(raw)
        except TrialImportError as exc:
            flash(str(exc), "error")
            return redirect(url_for("weighing_index"))

        name = request.form.get("name", "").strip() or Path(
            upload_file.filename
        ).stem[:120]
        batch_id = weighing_store.create_batch(name=name, plots=layout.plots)
        flash(
            f"已导入布置表：{len(layout.sites)} 个试点、{len(layout.blocks)} 个区组、"
            f"{layout.row_count} 个小区，可开始逐小区录入净重。",
            "success",
        )
        return redirect(url_for("weighing_batch", batch_id=batch_id))

    @app.get("/weighing/batch/<int:batch_id>")
    def weighing_batch(batch_id: int):
        batch = weighing_store.load_batch(batch_id)
        if batch is None:
            abort(404)
        plots = list(batch.plots)
        aggregates = block_aggregates(plots)
        missing = missing_plots(plots)
        summaries = compute_yields(plots)
        committed = weighing_store.yield_summary_rows(batch_id)
        return render_template(
            "weighing/batch.html",
            batch=batch,
            plots=plots,
            aggregates=aggregates,
            missing=missing,
            summaries=summaries,
            committed=committed,
        )

    @app.post("/weighing/batch/<int:batch_id>/plot/<int:plot_id>/weight")
    def weighing_save(batch_id: int, plot_id: int):
        if not weighing_store.batch_exists(batch_id):
            abort(404)
        plot = weighing_store.get_plot(batch_id, plot_id)
        if plot is None:
            flash("小区不存在或不属于当前称重批次，操作未生效。", "error")
            return redirect(url_for("weighing_batch", batch_id=batch_id))

        action = request.form.get("action", "")
        try:
            if action == "withdraw":
                weighing_store.withdraw_weight(batch_id, plot_id)
                flash(
                    f"已撤回 {plot['site']} · 区组{plot['block']} · "
                    f"{plot['plot_no']} 号小区（{plot['variety']}）的称重，"
                    "汇总已同步更新。",
                    "success",
                )
            else:
                try:
                    weight = validate_net_weight(request.form.get("net_weight", ""))
                except ValueError as exc:
                    flash(str(exc), "error")
                    return redirect(url_for("weighing_batch", batch_id=batch_id))
                weighing_store.save_weight(batch_id, plot_id, weight)
                flash(
                    f"已保存 {plot['site']} · 区组{plot['block']} · "
                    f"{plot['plot_no']} 号小区（{plot['variety']}）净重 "
                    f"{format(weight.normalize(), 'f')} 千克，汇总已同步更新。",
                    "success",
                )
        except WeighingError as exc:
            app.logger.warning("weighing save failed: %s", exc)
            flash(f"称重保存失败，仍沿用原称重与汇总。原因：{exc}", "error")
        return redirect(url_for("weighing_batch", batch_id=batch_id))

    @app.get("/weighing/batch/<int:batch_id>/yield.csv")
    def weighing_download(batch_id: int):
        if not weighing_store.batch_exists(batch_id):
            abort(404)
        rows = weighing_store.yield_summary_rows(batch_id)
        if not rows:
            flash(
                "当前还没有任何试点的区组全部称齐，暂无可下载的亩产；"
                "请先补录缺称小区。",
                "error",
            )
            return redirect(url_for("weighing_batch", batch_id=batch_id))

        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(["试点", "品种", "亩产"])
        for row in rows:
            writer.writerow([row["site"], row["variety"], row["yield_value"]])
        payload = buffer.getvalue().encode("utf-8-sig")
        filename = f"yield_summary_batch_{batch_id}.csv"
        return Response(
            payload,
            mimetype="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    @app.post("/weighing/batch/<int:batch_id>/delete")
    def weighing_delete(batch_id: int):
        if not weighing_store.batch_exists(batch_id):
            abort(404)
        weighing_store.delete_batch(batch_id)
        flash("称重批次及其称重与汇总已删除。", "success")
        return redirect(url_for("weighing_index"))

    @app.post("/weighing/samples/<path:filename>/load")
    def layout_sample_load(filename: str):
        if filename not in LAYOUT_SAMPLES:
            abort(404)
        path = SAMPLE_DIR / filename
        try:
            layout = parse_layout_csv(path.read_bytes())
        except (OSError, TrialImportError) as exc:
            flash(f"样例载入失败：{exc}", "error")
            return redirect(url_for("weighing_index"))
        batch_id = weighing_store.create_batch(
            name=f"样例：{LAYOUT_SAMPLES[filename]['title']}",
            plots=layout.plots,
        )
        flash(
            f"已载入称重布置样例：{len(layout.sites)} 个试点、{len(layout.blocks)} "
            f"个区组、{layout.row_count} 个小区。",
            "success",
        )
        return redirect(url_for("weighing_batch", batch_id=batch_id))

    @app.errorhandler(400)
    def bad_request(error):
        return (
            render_template("error.html", code=400, message=getattr(error, "description", "请求无效。")),
            400,
        )

    @app.errorhandler(404)
    def not_found(error):
        return render_template("error.html", code=404, message="页面或区试数据不存在。"), 404

    @app.errorhandler(413)
    def too_large(error):
        return (
            render_template(
                "error.html",
                code=413,
                message=f"上传文件超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB 限制。",
            ),
            413,
        )

    return app


def _csrf_token() -> str:
    token = session.get("_csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf"] = token
    return token


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=8000, debug=False)
