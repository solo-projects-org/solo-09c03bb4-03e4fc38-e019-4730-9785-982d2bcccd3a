"""HTTP 路由：同一套服务同时供 HTML 页面与 JSON API 调用。"""
from __future__ import annotations

from flask import (
    Blueprint, jsonify, redirect, render_template, request, url_for, flash,
)

from . import services
from .csv_parser import CsvError, parse_totals, parse_waybills
from .db import get_db

bp = Blueprint("main", __name__)


def _wants_json() -> bool:
    if request.path.startswith("/api/"):
        return True
    return request.headers.get("Accept", "").startswith("application/json")


def _fail(message: str, status: int = 400):
    if _wants_json():
        return jsonify({"ok": False, "error": message}), status
    flash(message, "error")
    return redirect(request.referrer or url_for("main.index"))


# ---------------------------------------------------------------- 页面

@bp.get("/")
def index():
    data = services.dashboard(get_db())
    return render_template("index.html", **data)


@bp.get("/batches")
def batches_page():
    rows = services.list_batches(get_db())
    return render_template("batches.html", batches=rows)


@bp.get("/batches/<int:batch_id>")
def batch_detail_page(batch_id: int):
    data = services.get_batch(get_db(), batch_id)
    if data is None:
        flash(f"批次 {batch_id} 不存在", "error")
        return redirect(url_for("main.batches_page"))
    return render_template("batch_detail.html", **data)


@bp.get("/station-month")
def station_month_page():
    station = request.args.get("station", "").strip()
    month = request.args.get("month", "").strip()
    view = None
    waybills = []
    if station and month:
        view = services.station_month_view(get_db(), station, month)
        waybills = services.list_waybills(get_db(), station, month)
    return render_template(
        "station_month.html", station=station, month=month,
        view=view, waybills=waybills,
    )


@bp.get("/healthz")
def healthz():
    get_db().execute("SELECT 1")
    return jsonify({"ok": True})


# ---------------------------------------------------------------- 核定总量

@bp.route("/totals/import", methods=["POST"])
def import_totals():
    file = request.files.get("file")
    if file is None:
        return _fail("请选择核定总量 CSV 文件")
    try:
        rows = parse_totals(file.read())
        result = services.import_totals(get_db(), rows)
    except (CsvError, services.ServiceError) as exc:
        return _fail(str(exc))
    if _wants_json():
        return jsonify({"ok": True, **result})
    flash(f"核定总量导入成功，覆盖/新增 {result['imported']} 个站月", "ok")
    return redirect(url_for("main.index"))


# ---------------------------------------------------------------- 磅单批次

@bp.route("/batches/upload", methods=["POST"])
def upload_batch():
    file = request.files.get("file")
    if file is None:
        return _fail("请选择磅单 CSV 文件")
    note = (request.form.get("note") or "").strip() or None
    try:
        rows = parse_waybills(file.read())
        result = services.upload_batch(get_db(), rows, note=note)
    except (CsvError, services.ServiceError) as exc:
        return _fail(str(exc))
    if _wants_json():
        return jsonify(
            {
                "ok": True,
                "batch_id": result.batch_id,
                "row_count": result.row_count,
                "new_count": result.new_count,
                "replaced_count": result.replaced_count,
                "cross_station_month_refs": result.cross_refs,
            }
        )
    flash(
        f"批次 #{result.batch_id} 已登记：{result.row_count} 车，"
        f"新单 {result.new_count}、替换单 {result.replaced_count}，"
        "待核准",
        "ok",
    )
    return redirect(url_for("main.batch_detail_page", batch_id=result.batch_id))


@bp.route("/batches/<int:batch_id>/approve", methods=["POST"])
def approve_batch(batch_id: int):
    try:
        result = services.approve_batch(get_db(), batch_id)
    except services.ServiceError as exc:
        return _fail(str(exc), status=404)
    if _wants_json():
        return jsonify({"ok": True, **result})
    if result.get("skipped"):
        flash(result["message"], "info")
    elif result["status"] == "APPROVED":
        affected = "、".join(f"{s}/{m}" for s, m in result.get(
            "affected_station_months", []))
        flash(
            f"批次 #{batch_id} 核准入账成功，凭据 #{result.get('voucher_id')} "
            f"已随账留存；涉及站月：{affected}", "ok",
        )
    else:
        flash(f"批次 #{batch_id} 已整批退回：{result.get('reason', '')}", "error")
    return redirect(url_for("main.batch_detail_page", batch_id=batch_id))


@bp.route("/batches/<int:batch_id>/discard", methods=["POST"])
def discard_batch(batch_id: int):
    try:
        result = services.discard_batch(get_db(), batch_id)
    except services.ServiceError as exc:
        return _fail(str(exc), status=404)
    if _wants_json():
        return jsonify({"ok": True, **result})
    if result.get("skipped"):
        flash(result["message"], "info")
    else:
        flash(f"批次 #{batch_id} 已作废，上传预览仍保留可回查", "ok")
    return redirect(url_for("main.batches_page"))


# ---------------------------------------------------------------- 查询 API / 写入 API

@bp.get("/api/station-month")
def api_station_month():
    station = request.args.get("station", "").strip()
    month = request.args.get("month", "").strip()
    if not station or not month:
        return jsonify({"ok": False, "error": "需要 station 与 month 参数"}), 400
    return jsonify(
        {"ok": True, **services.station_month_view(get_db(), station, month)}
    )


@bp.get("/api/batches")
def api_batches():
    return jsonify({"ok": True, "batches": services.list_batches(get_db())})


@bp.get("/api/batches/<int:batch_id>")
def api_batch_detail(batch_id: int):
    data = services.get_batch(get_db(), batch_id)
    if data is None:
        return jsonify({"ok": False, "error": "批次不存在"}), 404
    return jsonify({"ok": True, **data})


def _json_error(exc: Exception, status: int = 400):
    return jsonify({"ok": False, "error": str(exc)}), status


@bp.post("/api/totals/import")
def api_import_totals():
    file = request.files.get("file")
    if file is None:
        return _json_error(CsvError("请选择核定总量 CSV 文件"))
    try:
        rows = parse_totals(file.read())
        return jsonify({"ok": True, **services.import_totals(get_db(), rows)})
    except (CsvError, services.ServiceError) as exc:
        return _json_error(exc)


@bp.post("/api/batches/upload")
def api_upload_batch():
    file = request.files.get("file")
    if file is None:
        return _json_error(CsvError("请选择磅单 CSV 文件"))
    note = (request.form.get("note") or "").strip() or None
    try:
        rows = parse_waybills(file.read())
        result = services.upload_batch(get_db(), rows, note=note)
    except (CsvError, services.ServiceError) as exc:
        return _json_error(exc)
    return jsonify(
        {
            "ok": True,
            "batch_id": result.batch_id,
            "row_count": result.row_count,
            "new_count": result.new_count,
            "replaced_count": result.replaced_count,
            "cross_station_month_refs": result.cross_refs,
        }
    )


@bp.post("/api/batches/<int:batch_id>/approve")
def api_approve_batch(batch_id: int):
    try:
        return jsonify({"ok": True, **services.approve_batch(get_db(), batch_id)})
    except services.ServiceError as exc:
        return _json_error(exc, status=404)


@bp.post("/api/batches/<int:batch_id>/discard")
def api_discard_batch(batch_id: int):
    try:
        return jsonify({"ok": True, **services.discard_batch(get_db(), batch_id)})
    except services.ServiceError as exc:
        return _json_error(exc, status=404)
