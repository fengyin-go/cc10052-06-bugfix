"""结论评审队列领域服务：管理实验结论的评审流转、角色协同与办结归档。

数据链路位置：评审治理层，是实验结论进入业务决策前的最后一道人工关，消费
报告分发与异常处置的评审请求，把通过结论推送归档。

本版修复要点：
* 驳回按「实验编码 + 报告版次」精确匹配分发记录，``E1`` 不再跨伤 ``E10``；
* 驳回生成可查询的 *停止分发回执*，回执列出实际波及的暂停/在途冲突批次；
* 同一评审事件（幂等事件号或同一评审记录的重投）只生成一张回执；
* 已送达的真实回执不可变，驳回绝不覆盖其原时间、对象与结论版本。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.scope import (
    FLOW_LOCK,
    INFLIGHT_STATUSES,
    STOPPABLE_STATUSES,
    append_lifecycle,
    first_value,
    norm_version,
    now_iso,
    review_scope,
    scope_matches,
    version_equal,
)
from app.store import store

RECEIPT_TABLE = "_stop_receipts"


class ConclusionReviewService(BaseModuleService):
    MODULE = "conclusion_review"
    ENTITY = "评审记录"
    OPERATION_TERM = "校验"
    LIST_FIELDS = ["记录编号", "实验编码", "报告版次", "评审结论", "评审角色", "评审时间"]
    REQUIRED_FIELDS = ["记录编号", "实验编码", "评审结论"]
    STATUS_ORDER = ["待评审", "已通过", "已驳回"]
    ACTION_RULES = {"通过记录": "已通过", "驳回记录": "已驳回"}
    NEGATIVE_ACTIONS = ["驳回记录"]

    # ---- 动作分派：通用资源路由把动作名 + 上下文（原因/事件号/令牌）传进来 ----

    def run_action(
        self,
        entry_id: int,
        action: str,
        ctx: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str] | dict[str, Any]:
        ctx = ctx or {}
        if action in ("驳回记录", "驳回", "reject", "reject_record", "停止分发"):
            reason = first_value(ctx, (
                "reason", "remark", "驳回原因", "原因", "review_reason", "comment", "评审意见",
            ))
            return self.reject(entry_id, reason, ctx)
        if action in ("通过记录", "通过", "approve", "approve_record"):
            comment = first_value(ctx, ("comment", "意见", "评审意见", "remark"))
            return self.approve(entry_id, comment, ctx)
        return super().run_action(entry_id, action, ctx)

    # ---- 业务扩展：评审流转与结论归档 ----

    def approve(
        self,
        entry_id: int,
        comment: str,
        ctx: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """通过评审记录并把结论推送到实验归档库。"""
        with FLOW_LOCK:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return {"ok": False, "message": f"评审记录 {entry_id} 不存在"}
            if entry.get("status") == "已通过":
                return {
                    "ok": True,
                    "replayed": True,
                    "entry": entry,
                    "message": f"记录 {entry.get('记录编号')} 已通过，重复通过事件已忽略",
                }
            if entry.get("status") != "待评审":
                return {"ok": False, "entry": entry, "message": "仅待评审记录可通过"}
            entry["status"] = "已通过"
            entry["pending"] = False
            entry["abnormal"] = False
            entry["评审时间"] = now_iso()
            entry["评审意见"] = comment or "同意采纳"
            archive_rows = store.rows("exp_archive")
            archive_rows.append({
                "id": max((int(r.get("id", 0)) for r in archive_rows), default=0) + 1,
                "实验编码": entry.get("实验编码", ""),
                "结束时间": now_iso(),
                "结论摘要": f"评审通过：{entry.get('评审结论', '')}",
                "归档位置": f"review/{entry.get('记录编号', '')}",
                "保留等级": "标准",
                "status": "待归档",
                "pending": True,
                "abnormal": False,
            })
            return {"ok": True, "entry": entry,
                    "message": f"记录 {entry.get('记录编号')} 已通过并推送归档"}

    # ---- 停止分发回执 ----

    @staticmethod
    def _receipt_rows() -> list[dict[str, Any]]:
        return store.rows(RECEIPT_TABLE)

    def find_receipt(self, receipt_no: str) -> dict[str, Any] | None:
        if not receipt_no:
            return None
        return next(
            (r for r in self._receipt_rows() if str(r.get("回执编号", "")) == str(receipt_no)),
            None,
        )

    def latest_receipt_for(self, review_id: int) -> dict[str, Any] | None:
        candidates = [r for r in self._receipt_rows()
                      if int(r.get("评审记录ID", 0) or 0) == int(review_id)]
        return max(candidates, key=lambda r: int(r.get("id", 0) or 0), default=None)

    def reject(
        self,
        entry_id: int,
        reason: str,
        ctx: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """驳回指定报告版次的评审结论，按精确范围暂停分发并出具停止回执。

        重投语义：携带相同 ``event_id``/``idempotency_key`` 的请求，或对同一条
        已驳回评审记录的重复驳回，都返回首次回执，不再暂停/生成第二张回执。
        """
        ctx = ctx or {}
        reason = (reason or "").strip()
        event_key = first_value(ctx, (
            "event_id", "eventId", "idempotency_key", "idempotencyKey",
            "事件编号", "事件ID", "幂等键",
        ))
        with FLOW_LOCK:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return {"ok": False, "message": f"评审记录 {entry_id} 不存在或已归档"}

            # 幂等：同一评审事件号重投，直接返回原回执。
            if event_key:
                existed = next(
                    (r for r in self._receipt_rows() if str(r.get("事件编号", "")) == event_key),
                    None,
                )
                if existed is not None:
                    return {
                        "ok": True,
                        "replayed": True,
                        "idempotent_replay": True,
                        "receipt": existed,
                        "entry": entry,
                        "affected": existed.get("affected", []),
                        "message": f"驳回事件 {event_key} 已处理，返回原停止分发回执",
                    }

            if entry.get("status") == "已驳回":
                prior = self.latest_receipt_for(entry_id)
                if prior is not None:
                    return {
                        "ok": True,
                        "replayed": True,
                        "idempotent_replay": True,
                        "receipt": prior,
                        "entry": entry,
                        "affected": prior.get("affected", []),
                        "message": "该评审记录已驳回，重复事件未重复生成停止回执",
                    }
                return {"ok": False, "entry": entry, "message": "仅待评审记录可驳回"}

            if entry.get("status") != "待评审":
                return {"ok": False, "entry": entry, "message": "仅待评审记录可驳回"}
            if not reason:
                return {"ok": False, "entry": entry, "message": "驳回必须填写原因"}

            exp, version, target_code = review_scope(entry)

            # 界面确认过的版次与服务端记录必须一致，防止旧弹窗驳回错目标。
            confirmed_version = first_value(ctx, (
                "确认报告版次", "报告版次", "confirm_version", "target_version", "version",
            ))
            if confirmed_version and version and not version_equal(confirmed_version, version):
                return {
                    "ok": False,
                    "entry": entry,
                    "code": "version_mismatch",
                    "message": f"确认的报告版次 {norm_version(confirmed_version)} 与评审记录"
                               f"锁定的 {version} 不一致，已拒绝驳回",
                }

            # ---- 状态流转 ----
            epoch = int(entry.get("驳回次数", 0) or 0) + 1
            receipt_no = f"SR-{entry.get('记录编号') or entry_id}-R{epoch}"
            if self.find_receipt(receipt_no) is not None:
                receipt_no = f"SR-{entry_id}-{epoch}-{max((int(r.get('id', 0)) for r in self._receipt_rows()), default=0) + 1}"
            entry["status"] = "已驳回"
            entry["pending"] = False
            entry["abnormal"] = True
            entry["驳回原因"] = reason
            entry["评审时间"] = entry.get("评审时间") or now_iso()
            entry["驳回时间"] = now_iso()
            entry["驳回次数"] = epoch
            entry["实验编码"] = exp or entry.get("实验编码", "")
            if version and not entry.get("报告版次"):
                entry["报告版次"] = version

            # ---- 精确范围扫描分发记录 ----
            paused: list[dict[str, Any]] = []
            conflicts: list[dict[str, Any]] = []
            preserved: list[dict[str, Any]] = []
            matched: list[dict[str, Any]] = []
            for row in store.rows("report_dist"):
                if not scope_matches(row, entry):
                    continue
                matched.append(row)
                status = str(row.get("status", ""))
                brief = {
                    "id": row.get("id"),
                    "分发批次": row.get("分发批次", ""),
                    "报告编码": row.get("报告编码", ""),
                    "接收方": row.get("接收方", ""),
                    "分发渠道": row.get("分发渠道", ""),
                    "原状态": status,
                }
                if status in {"已送达"} or row.get("送达回执"):
                    # 已送达的真实回执不可变：保留原时间、对象、结论版本。
                    preserved.append({**brief, "处置": "已送达回执保留"})
                    continue
                if (status in INFLIGHT_STATUSES or row.get("claim_token") or row.get("在途写入")
                        or row.get("in_flight") or row.get("inflight") or row.get("在途")):
                    # 在途写入不直接覆盖：挂冲突与回执，等提交时按顺序裁决。
                    row["驳回冲突"] = True
                    row["停止回执编号"] = receipt_no
                    row["驳回原因"] = reason
                    row["阻断评审记录"] = entry.get("记录编号", "")
                    row["阻断结论版本"] = version
                    row["冲突时间"] = now_iso()
                    append_lifecycle(
                        row, "驳回冲突",
                        f"{exp} {version} 结论被驳回，在途写入等待提交裁决",
                        f"停止回执 {receipt_no}；原因：{reason}",
                    )
                    conflicts.append({**brief, "处置": "在途冲突待裁决"})
                    continue
                if status in STOPPABLE_STATUSES or status not in {"已暂停", "送达失败"}:
                    # 排队中/待领取等尚未送达的请求一律暂停，禁止继续办理。
                    row["status"] = "已暂停"
                    row["送达状态"] = "已暂停"
                    row["pending"] = True
                    row["abnormal"] = True
                    row["blocked"] = True
                    row["暂停原因"] = f"结论驳回停止分发：{reason}"
                    row["失败原因"] = f"结论被驳回，停止分发：{reason}"
                    row["驳回原因"] = reason
                    row["停止回执编号"] = receipt_no
                    row["评审记录编号"] = entry.get("记录编号", "")
                    row["阻断评审记录ID"] = entry.get("id")
                    row["实验编码"] = exp or row.get("实验编码", "")
                    row["报告版次"] = version
                    row["阻断结论版本"] = version
                    row["暂停时间"] = now_iso()
                    append_lifecycle(
                        row, "已暂停",
                        f"按驳回结论暂停（{exp} {version}）",
                        f"评审记录 {entry.get('记录编号', '')} 已驳回；原因：{reason}",
                    )
                    paused.append({**brief, "处置": "已暂停"})
                elif status == "已暂停":
                    paused.append({**brief, "处置": "已暂停"})

            receipt_rows = self._receipt_rows()
            receipt_id = max((int(r.get("id", 0)) for r in receipt_rows), default=0) + 1
            affected = [int(x["id"]) for x in paused + conflicts if x.get("id") is not None]
            receipt: dict[str, Any] = {
                "id": receipt_id,
                "回执编号": receipt_no,
                "回执类型": "停止分发回执",
                "事件编号": event_key or f"review-reject-{entry_id}-{epoch}",
                "评审记录ID": entry.get("id"),
                "评审记录": entry.get("记录编号", ""),
                "记录编号": entry.get("记录编号", ""),
                "实验编码": exp,
                "报告版次": version,
                "结论版本": version,
                "报告编码": target_code,
                "评审结论": entry.get("评审结论", ""),
                "驳回原因": reason,
                "生成时间": now_iso(),
                "评审时间": entry.get("评审时间", ""),
                "paused": paused,
                "conflicts": conflicts,
                "preserved_delivered": preserved,
                "matched_count": len(matched),
                "暂停数量": len(paused),
                "冲突数量": len(conflicts),
                "保留送达数量": len(preserved),
                "affected": affected,
                "affected_entries": affected,
                "affected_batches": [x.get("分发批次", "") for x in paused + conflicts],
                "受影响批次": [x.get("分发批次", "") for x in paused + conflicts],
                "波及分发": paused + conflicts,
                "items": paused + conflicts,
                "status": "已出具",
            }
            receipt_rows.append(receipt)
            entry["停止回执编号"] = receipt_no
            entry["停止分发回执"] = receipt
            entry["停止回执"] = receipt
            entry["receipt"] = receipt
            entry["receipts"] = [receipt]

            # 把回执对象回写到实际波及的分发记录，GET 单条即可查询依据。
            for row in store.rows("report_dist"):
                if int(row.get("id", 0) or 0) in set(affected):
                    row["停止回执"] = receipt

            batch_codes = [str(x.get("分发批次", "")) for x in paused + conflicts if x.get("分发批次")]
            message = (
                f"记录 {entry.get('记录编号')} 已驳回；{exp} {version} 出具停止分发回执 "
                f"{receipt_no}：暂停 {len(paused)} 条，在途冲突 {len(conflicts)} 条"
                + (f"（波及批次：{'、'.join(batch_codes)}）" if batch_codes else "")
                + (f"，保留已送达回执 {len(preserved)} 条" if preserved else "")
            )
            return {
                "ok": True,
                "receipt": receipt,
                "stop_receipt": receipt,
                "data": receipt,
                "entry": entry,
                "receipt_id": receipt_id,
                "receipt_no": receipt_no,
                "stop_receipt_no": receipt_no,
                "停止回执编号": receipt_no,
                "affected": affected,
                "affected_entries": affected,
                "affected_count": len(affected),
                "stopped": [int(x["id"]) for x in paused if x.get("id") is not None],
                "stopped_count": len(paused),
                "stopped_batches": [x.get("分发批次", "") for x in paused],
                "paused": [int(x["id"]) for x in paused if x.get("id") is not None],
                "conflicts": [int(x["id"]) for x in conflicts if x.get("id") is not None],
                "message": message,
            }

    def reject_by_ref(self, ref: Any, reason: str, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        """按 id / 记录编号找到评审记录后驳回，供集合级 REST 入口使用。"""
        entry: dict[str, Any] | None = None
        if isinstance(ref, int) or (isinstance(ref, str) and str(ref).isdigit()):
            entry = store.find(self.MODULE, int(ref))
        if entry is None and ref not in (None, ""):
            entry = next(
                (r for r in store.rows(self.MODULE)
                 if str(r.get("记录编号", "")) == str(ref)
                 or str(r.get("id", "")) == str(ref)),
                None,
            )
        if entry is None:
            return {"ok": False, "message": f"找不到评审记录：{ref}"}
        return self.reject(int(entry["id"]), reason, ctx)

    def batch_approve(self) -> dict[str, Any]:
        """批量通过全部待评审记录。"""
        pending = [r for r in store.rows(self.MODULE) if r.get("status") == "待评审"]
        done = sum(1 for r in pending if self.approve(int(r.get("id", 0)), "").get("ok"))
        return {"ok": True, "message": f"批量通过 {done}/{len(pending)} 条评审"}

    def consume_from_report_dist(self, exp_code: str) -> list[dict[str, Any]]:
        """读取报告分发的送达记录，作为评审证据材料（实验编码精确匹配）。"""
        result = []
        for r in store.rows("report_dist"):
            exp, _ = scope_parse(r)
            if exp_code and exp != exp_code:
                continue
            if r.get("status") == "已送达":
                result.append({
                    "报告编码": r.get("报告编码", ""),
                    "接收方": r.get("接收方", ""),
                    "送达时间": r.get("送达时间", ""),
                    "结论版本": r.get("结论版本", ""),
                })
        return result

    def consume_from_anomaly_metric(self, exp_code: str) -> list[dict[str, Any]]:
        """读取指标异常检测的待确认事件，合并进评审材料。"""
        return [
            {"异常编号": r.get("异常编号", ""), "异常评分": r.get("异常评分", "")}
            for r in store.rows("anomaly_metric")
            if r.get("status") in ("待确认", "已确认")
            and exp_code in str(r.get("指标编码", ""))
        ]

    def reopen_rejected(self, entry_id: int) -> dict[str, Any]:
        """重开已驳回记录：修正结论后回到待评审。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None or entry.get("status") != "已驳回":
            return {"ok": False, "message": "仅已驳回记录可重开"}
        entry["status"] = "待评审"
        entry["pending"] = True
        entry["abnormal"] = False
        entry["重开次数"] = str(int(entry.get("重开次数", "0") or 0) + 1)
        return {"ok": True, "message": f"记录已重开（第 {entry['重开次数']} 次）"}

    def export_review_queue(self) -> list[dict[str, Any]]:
        """导出待评审队列，供指标查询服务展示办结进度。"""
        return [
            {
                "记录编号": r.get("记录编号", ""),
                "实验编码": r.get("实验编码", ""),
                "评审角色": r.get("评审角色", ""),
                "进入时间": r.get("评审时间", ""),
            }
            for r in store.rows(self.MODULE) if r.get("status") == "待评审"
        ]


def scope_parse(row: dict[str, Any]) -> tuple[str, str]:
    """模块内复用，避免顶部循环引用顾虑。"""
    from app.services.scope import parse_report_scope
    return parse_report_scope(row)
