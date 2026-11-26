"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。"""
from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.schemas import ActionPayload, ActionResult, EntryPayload, PageResult
from app.services import service_for
from app.store import store

router = APIRouter(prefix="/api", tags=["业务资源"])


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


async def body_context(request: Request) -> dict[str, Any]:
    """把 JSON 请求体、查询参数和幂等头合并成宽松的动作上下文。"""
    ctx: dict[str, Any] = {}
    try:
        data = await request.json()
        if isinstance(data, dict):
            ctx.update(data)
    except Exception:
        pass
    ctx.update({k: v for k, v in request.query_params.items() if k not in ctx})
    event_header = (
        request.headers.get("idempotency-key")
        or request.headers.get("x-idempotency-key")
        or request.headers.get("x-event-id")
    )
    if event_header:
        ctx.setdefault("event_id", event_header)
        ctx.setdefault("idempotency_key", event_header)
    reason = ctx.get("reason") or ctx.get("remark") or ctx.get("驳回原因") or ctx.get("原因")
    if reason:
        ctx["reason"] = str(reason)
    return ctx


def action_context(payload: ActionPayload, request: Request) -> dict[str, Any]:
    ctx = payload.model_dump(exclude_none=True)
    reason = (
        payload.reason
        or payload.remark
        or ctx.get("驳回原因")
        or ctx.get("原因")
    )
    if reason:
        ctx["reason"] = str(reason)
    event = (
        payload.event_id
        or payload.idempotency_key
        or request.headers.get("idempotency-key")
        or request.headers.get("x-event-id")
    )
    if event:
        ctx.setdefault("event_id", event)
        ctx.setdefault("idempotency_key", event)
    token = payload.claim_token or ctx.get("token")
    if token:
        ctx["claim_token"] = token
    return ctx


def to_action_result(outcome: Any) -> ActionResult:
    """领域服务既有的 ``(entry, message)`` 与新的富 dict 结果都能序列化。"""
    if isinstance(outcome, tuple):
        entry, message = outcome
        return ActionResult(ok=entry is not None, message=message, entry=entry)
    if isinstance(outcome, dict):
        body = dict(outcome)
        body.setdefault("ok", True)
        body.setdefault("message", "")
        return ActionResult(**body)
    return ActionResult(ok=False, message="领域服务返回了无法识别的结果")


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    return PageResult(items=items, total=total, page=page, size=size)


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
    output = io.StringIO()
    output.write("\ufeff")  # UTF-8 BOM，Excel 打开中文不乱码
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", *service.LIST_FIELDS, "status"])
    for item in items:
        values = [item.get("id"), *(item.get(field, "") for field in service.LIST_FIELDS),
                  item.get("status", "")]
        writer.writerow([
            "'" + str(value) if str(value or "").startswith(("=", "+", "-", "@")) else value
            for value in values
        ])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{module}.csv"'},
    )


# ---- 专用查询/动作入口（必须在 /{module}/{entry_id} 之前注册固定两段路径） ----

@router.get("/report_dist/trace")
def report_trace_by_query(report_code: str = Query(default=""), batch: str = Query(default="")):
    service = require_service("report_dist")
    return service.trace_by_code(report_code=report_code, batch=batch)


@router.post("/conclusion_review/reject")
async def reject_review_by_ref(request: Request):
    ctx = await body_context(request)
    service = require_service("conclusion_review")
    ref = ctx.get("id") or ctx.get("entry_id") or ctx.get("评审记录ID") or ctx.get("记录编号")
    return service.reject_by_ref(ref, str(ctx.get("reason", "")), ctx)


@router.post("/conclusion_review/events")
@router.post("/conclusion_review/event")
async def review_event_envelope(request: Request):
    """评审事件投递/重投入口：同一 event_id 重放只产生一次副作用。"""
    ctx = await body_context(request)
    service = require_service("conclusion_review")
    event_type = str(ctx.get("event_type") or ctx.get("type") or ctx.get("action") or "reject")
    ref = (ctx.get("review_id") or ctx.get("id") or ctx.get("entry_id")
           or ctx.get("评审记录ID") or ctx.get("记录编号"))
    if any(word in event_type for word in ("approv", "通过")):
        entry = None
        if ref not in (None, ""):
            entry = store.find("conclusion_review", int(ref)) if str(ref).isdigit() else next(
                (r for r in store.rows("conclusion_review") if str(r.get("记录编号")) == str(ref)), None)
        if entry is None:
            return {"ok": False, "message": f"找不到评审记录：{ref}"}
        return service.approve(int(entry["id"]), str(ctx.get("comment") or ctx.get("reason") or ""), ctx)
    return service.reject_by_ref(ref, str(ctx.get("reason", "") or ctx.get("驳回原因", "")), ctx)


@router.post("/report_dist/claim")
async def claim_distribution_queue(request: Request):
    ctx = await body_context(request)
    service = require_service("report_dist")
    ref = ctx.get("id") or ctx.get("entry_id") or ctx.get("分发记录ID")
    if ref not in (None, "") and str(ref).isdigit():
        return service.claim(int(ref), ctx)
    if ref not in (None, ""):
        row = next((r for r in store.rows(service.MODULE)
                    if str(r.get("分发批次", "")) == str(ref)), None)
        if row is not None:
            return service.claim(int(row["id"]), ctx)
    return service.claim_next(ctx)


@router.get("/stop_receipt/lookup")
def lookup_stop_receipt(receipt_no: str = Query(default=""), event_id: str = Query(default="")):
    service = require_service("stop_receipt")
    receipt = service.find_by_no(receipt_no) if receipt_no else None
    if receipt is None and event_id:
        receipt = next(
            (r for r in service.list_entries(page=1, size=1000)[0]
             if str(r.get("事件编号", "")) == event_id),
            None,
        )
    return {"ok": receipt is not None, "receipt": receipt}


@router.get("/conclusion_review/receipts")
def list_review_receipts(review_id: int | None = Query(default=None)):
    # 必须注册在 /{module}/{entry_id} 之前，否则 "receipts" 会被当作 entry_id 触发 422。
    service = require_service("conclusion_review")
    rows = service._receipt_rows()  # noqa: SLF001 - 只读查询内部回执表
    if review_id is not None:
        rows = [r for r in rows if int(r.get("评审记录ID", 0) or 0) == review_id]
    return {"ok": True, "items": rows, "total": len(rows)}


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload) -> ActionResult:
    service = require_service(module)
    entry, missing = service.create_entry(payload.values)
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: int, payload: ActionPayload, request: Request) -> ActionResult:
    service = require_service(module)
    ctx = action_context(payload, request)
    # 查询参数也并入上下文（body 优先），兼容 ?reason=...&event_id=... 形式的重投。
    for key, value in request.query_params.items():
        ctx.setdefault(key, value)
    if not ctx.get("reason") and ctx.get("原因"):
        ctx["reason"] = ctx["原因"]
    outcome = service.run_action(entry_id, payload.action.strip(), ctx)
    return to_action_result(outcome)


# ---- 领域专用 REST 别名：路径更贴近“驳回 / 领取 / 提交 / 轨迹”语义 ----

@router.post("/conclusion_review/{entry_id}/reject")
async def reject_review(entry_id: int, request: Request):
    ctx = await body_context(request)
    service = require_service("conclusion_review")
    return service.reject(entry_id, str(ctx.get("reason", "")), ctx)


@router.get("/conclusion_review/{entry_id}/receipt")
def review_receipt(entry_id: int):
    service = require_service("conclusion_review")
    receipt = service.latest_receipt_for(entry_id)
    return {"ok": receipt is not None, "receipt": receipt}


@router.get("/conclusion_review/{entry_id}/stop-receipt")
def review_stop_receipt(entry_id: int):
    service = require_service("conclusion_review")
    receipt = service.latest_receipt_for(entry_id)
    return {"ok": receipt is not None, "receipt": receipt, "停止分发回执": receipt}


@router.post("/report_dist/{entry_id}/claim")
async def claim_distribution(entry_id: int, request: Request):
    ctx = await body_context(request)
    service = require_service("report_dist")
    return service.claim(entry_id, ctx)


@router.post("/report_dist/{entry_id}/complete")
async def complete_distribution(entry_id: int, request: Request):
    ctx = await body_context(request)
    service = require_service("report_dist")
    return service.complete(entry_id, ctx)


@router.post("/report_dist/{entry_id}/dispatch")
async def dispatch_distribution(entry_id: int, request: Request):
    ctx = await body_context(request)
    service = require_service("report_dist")
    return service.dispatch(entry_id, ctx)


@router.get("/report_dist/{entry_id}/trace")
def distribution_trace(entry_id: int):
    service = require_service("report_dist")
    return service.trace(entry_id)
