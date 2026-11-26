"""报告分发领域服务：管理分析报告的分发批次、多渠道送达与失败重投。

数据链路位置：报告分发层，是实验评估数据流出平台的最后一环，消费报告生成器
的成品报告，把送达回执写回报告生成器形成闭环。

本版修复要点：
* 分发/领取前按「实验编码 + 报告版次」核对同一份评审结论，E1 的驳回不能
  跨到 E10-R1，E1-R1/R3 也不受 E1-R2 驳回影响；
* 领取入口对队列项要么执行送达、要么按驳回回执拒绝并置「已暂停」；
* 在途写入与驳回冲突时按提交顺序裁决，完整保留领取/提交/裁决的生命周期；
* 已送达的真实回执不可变：原送达时间、接收对象、结论版本始终保留；
* 同一送达/领取事件重投不会重复完成分发。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.scope import (
    FLOW_LOCK,
    INFLIGHT_STATUSES,
    PAUSED_STATUSES,
    STOPPABLE_STATUSES,
    append_lifecycle,
    find_blocking_review,
    first_value,
    now_iso,
    parse_report_scope,
    review_scope,
)
from app.store import store


class ReportDistService(BaseModuleService):
    MODULE = "report_dist"
    ENTITY = "分发记录"
    OPERATION_TERM = "校验"
    LIST_FIELDS = [
        "分发批次", "报告编码", "接收方", "分发渠道", "送达状态",
        "实验编码", "报告版次", "结论版本", "停止回执编号", "驳回原因",
    ]
    REQUIRED_FIELDS = ["分发批次", "报告编码", "接收方"]
    STATUS_ORDER = ["排队中", "已送达", "送达失败"]
    ACTION_RULES = {"开始分发": "已送达", "重试分发": "送达失败"}
    NEGATIVE_ACTIONS = []

    # ---- 动作分派 ----

    def run_action(
        self,
        entry_id: int,
        action: str,
        ctx: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str] | dict[str, Any]:
        ctx = ctx or {}
        if action in ("开始分发", "分发", "dispatch", "send"):
            return self.dispatch(entry_id, ctx)
        if action in ("领取", "领取任务", "领取分发", "领取队列项", "认领", "受理",
                      "claim", "pick", "pick_up", "receive", "accept"):
            return self.claim(entry_id, ctx)
        if action in ("确认送达", "完成分发", "完成领取", "complete", "deliver", "commit"):
            return self.complete(entry_id, ctx)
        if action in ("查询轨迹", "轨迹", "trace"):
            return self.trace(entry_id)
        return super().run_action(entry_id, action, ctx)

    # ---- 评审范围核对 ----

    def list_entries(self, **kwargs):  # type: ignore[override]
        items, total = super().list_entries(**kwargs)
        for row in items:
            self._annotate_state(row)
        return items, total

    @staticmethod
    def _annotate_state(row: dict[str, Any]) -> None:
        """补充分发页三态分组与可办理标记，方便页面/调用方直接决策。"""
        status = str(row.get("status", ""))
        if status == "已送达" or isinstance(row.get("送达回执"), dict):
            bucket, actionable = "已送达", False
        elif status in PAUSED_STATUSES or (row.get("blocked") and status not in INFLIGHT_STATUSES):
            bucket, actionable = "已暂停", False
        else:
            # 排队中/待领取/分发中（在途）/送达失败（可重试）都属于尚可继续，
            # 真正办理时服务端还会再做一次评审范围核对。
            bucket, actionable = "尚可继续", True
        row["状态分组"] = bucket
        row["bucket"] = bucket
        row["可办理"] = actionable
        row["can_handle"] = actionable

    def _scope_check(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        return find_blocking_review(entry)

    def _stop_receipt(self, receipt_no: Any) -> dict[str, Any] | None:
        if not receipt_no:
            return None
        return next(
            (r for r in store.rows("_stop_receipts") if str(r.get("回执编号", "")) == str(receipt_no)),
            None,
        )

    def _pause_for_blocker(
        self,
        entry: dict[str, Any],
        blocker: dict[str, Any],
    ) -> dict[str, Any]:
        """把队列项按驳回结论暂停，并写回可查询的原因/回执。"""
        _, version, _ = review_scope(blocker)
        receipt_no = entry.get("停止回执编号") or blocker.get("停止回执编号") or ""
        reason = str(blocker.get("驳回原因", "") or "结论已驳回，停止分发")
        entry["status"] = "已暂停"
        entry["送达状态"] = "已暂停"
        entry["pending"] = True
        entry["abnormal"] = True
        entry["blocked"] = True
        entry["暂停原因"] = f"结论驳回停止分发：{reason}"
        entry["失败原因"] = f"结论被驳回，停止分发：{reason}"
        entry["驳回原因"] = reason
        if receipt_no:
            entry["停止回执编号"] = receipt_no
        entry["评审记录编号"] = blocker.get("记录编号", "")
        entry["阻断评审记录ID"] = blocker.get("id")
        if version:
            entry["阻断结论版本"] = version
            entry.setdefault("报告版次", version)
        entry["暂停时间"] = entry.get("暂停时间") or now_iso()
        append_lifecycle(
            entry, "领取拒绝" if not entry.get("claim_token") else "已暂停",
            "领取/分发核对评审范围时命中已驳回结论，队列项被拒绝办理",
            f"评审记录 {blocker.get('记录编号', '')}（{version}）已驳回；原因：{reason}",
        )
        return self._stop_receipt(receipt_no) or {
            "回执编号": receipt_no,
            "驳回原因": reason,
            "实验编码": blocker.get("实验编码", ""),
            "报告版次": version,
        }

    # ---- 实际送达 ----

    def _deliver(
        self,
        entry: dict[str, Any],
        review: dict[str, Any] | None,
        ctx: dict[str, Any],
    ) -> dict[str, Any]:
        # 真实回执一旦生成，时间/对象/结论版本永不覆盖。
        existing_receipt = entry.get("送达回执") if isinstance(entry.get("送达回执"), dict) else None
        delivered_at = str(entry.get("送达时间", "") or (existing_receipt or {}).get("送达时间", "")) or now_iso()
        exp, version = parse_report_scope(entry)
        if review is not None:
            r_exp, r_ver, _ = review_scope(review)
            exp = exp or r_exp
            version = version or r_ver

        count = int(entry.get("送达次数", 0) or 0) + 1
        receipt_no = existing_receipt.get("回执编号") if existing_receipt else f"DR-{entry.get('id')}-{count}"
        receipt = {
            "回执编号": receipt_no,
            "回执类型": "实际送达回执",
            "分发批次": entry.get("分发批次", ""),
            "报告编码": entry.get("报告编码", ""),
            "对象": entry.get("接收方", ""),
            "接收方": entry.get("接收方", ""),
            "分发渠道": entry.get("分发渠道", "站内信"),
            "送达时间": delivered_at,
            "结论版本": version or entry.get("结论版本", ""),
            "实验编码": exp,
            "评审记录编号": (review or {}).get("记录编号", entry.get("评审记录编号", "")),
            "核对时间": entry.get("核对时间") or now_iso(),
            "事件编号": first_value(ctx, ("event_id", "idempotency_key", "事件编号")),
        }
        entry["status"] = "已送达"
        entry["送达状态"] = "已送达"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["blocked"] = False
        entry["送达时间"] = delivered_at
        entry["实际送达时间"] = delivered_at
        entry["结论版本"] = receipt["结论版本"]
        entry["实验编码"] = exp
        entry["delivery_valid"] = True
        entry["投递有效性"] = "有效"
        entry["有效性判定依据"] = (
            f"提交时 {version or '对应版次'} 评审结论"
            + (f"（{receipt['评审记录编号']}）" if receipt["评审记录编号"] else "")
            + "未被驳回，核对通过后送达"
        )
        entry["送达回执"] = receipt
        entry["delivery_receipt"] = receipt
        entry["送达次数"] = count
        append_lifecycle(
            entry, "已送达",
            f"经 {entry.get('分发渠道', '站内信')} 送达 {entry.get('接收方', '')}",
            entry["有效性判定依据"],
        )

        # 闭环：把回执写回报告生成器（报告不存在时不阻断 E10-R1 这类直接登记的分发）。
        report_code = str(entry.get("报告编码", ""))
        report = next(
            (r for r in store.rows("report_gen") if r.get("报告编码") == report_code),
            None,
        )
        if report is not None:
            report["分发回执"] = f"已送达:{entry.get('分发渠道', '')}:{receipt_no}"
        return receipt

    def dispatch(self, entry_id: int, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        """执行分发送达；服务端按报告版次核对评审结论，驳回范围内拒绝送达。"""
        ctx = ctx or {}
        with FLOW_LOCK:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return {"ok": False, "message": f"分发记录 {entry_id} 不存在"}

            # 幂等：已经送达的记录重投「开始分发」，返回原回执，不重复完成。
            if entry.get("status") == "已送达" or isinstance(entry.get("送达回执"), dict):
                receipt = entry.get("送达回执")
                return {
                    "ok": True,
                    "replayed": True,
                    "idempotent_replay": True,
                    "entry": entry,
                    "delivery_receipt": receipt,
                    "message": f"{entry.get('分发批次', '')} 已送达，重复分发事件未再次执行",
                }

            blocker, review = self._scope_check(entry)
            if blocker is not None:
                receipt = self._pause_for_blocker(entry, blocker)
                return {
                    "ok": False,
                    "code": "review_rejected",
                    "blocked": True,
                    "entry": entry,
                    "receipt": receipt,
                    "stop_receipt": receipt,
                    "message": (
                        f"报告 {entry.get('报告编码')} 的评审结论已驳回"
                        f"（{blocker.get('记录编号', '')}），停止分发：{blocker.get('驳回原因', '')}"
                    ),
                }

            status = str(entry.get("status", ""))
            if status not in STOPPABLE_STATUSES and status not in INFLIGHT_STATUSES:
                return {"ok": False, "entry": entry, "message": "仅排队中/待领取批次可分发"}

            # 报告生成器里确实存在但尚未完成的报告，保留原有的失败联动。
            report_code = str(entry.get("报告编码", ""))
            report = next(
                (r for r in store.rows("report_gen") if r.get("报告编码") == report_code),
                None,
            )
            if report is not None and report.get("status") != "已完成":
                entry["status"] = "送达失败"
                entry["abnormal"] = True
                entry["失败原因"] = "报告未完成或不存在"
                append_lifecycle(entry, "送达失败", "报告未完成或不存在", f"report_gen.status={report.get('status')}")
                return {"ok": False, "entry": entry,
                        "message": f"报告 {report_code} 未完成，分发失败"}

            receipt = self._deliver(entry, review, ctx)
            return {
                "ok": True,
                "entry": entry,
                "delivery_receipt": receipt,
                "receipt": receipt,
                "message": f"报告已通过 {entry.get('分发渠道', '站内信')} 送达 {entry.get('接收方', '')}",
            }

    # ---- 领取入口 ----

    def claim(self, entry_id: int, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        """领取队列项。

        默认按评审范围 *原子地执行或拒绝* 队列项；若请求显式要求
        ``prepare/hold/two_phase``，则只做范围核对并占位，返回 claim_token，
        供在途写入稍后提交。
        """
        ctx = ctx or {}
        prepare_only = bool(
            ctx.get("prepare") or ctx.get("hold") or ctx.get("two_phase")
            or ctx.get("mode") == "prepare" or ctx.get("阶段") == "准备"
        )
        with FLOW_LOCK:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return {"ok": False, "message": f"分发记录 {entry_id} 不存在"}

            if entry.get("status") == "已送达":
                return {
                    "ok": True, "replayed": True, "entry": entry,
                    "delivery_receipt": entry.get("送达回执"),
                    "message": "该队列项已送达，领取事件按幂等重投处理",
                }

            blocker, review = self._scope_check(entry)
            if blocker is not None:
                receipt = self._pause_for_blocker(entry, blocker)
                return {
                    "ok": False, "code": "review_rejected", "blocked": True,
                    "entry": entry, "receipt": receipt, "stop_receipt": receipt,
                    "message": f"领取被拒绝：{blocker.get('驳回原因', '评审结论已驳回')}",
                }

            if prepare_only:
                if entry.get("claim_token") and entry.get("status") in INFLIGHT_STATUSES:
                    return {
                        "ok": True, "replayed": True, "entry": entry,
                        "claim_token": entry["claim_token"],
                        "message": "该队列项已被领取，返回原在途写入令牌",
                    }
                _, version, _ = review_scope(review or {})
                token = first_value(ctx, ("claim_token", "token")) or f"claim-{entry_id}-{max(int(entry.get('领取次数', 0) or 0), 0) + 1}"
                entry["status"] = "分发中"
                entry["pending"] = True
                entry["claim_token"] = token
                entry["领取令牌"] = token
                entry["在途写入"] = True
                entry["领取人"] = first_value(ctx, ("operator", "领取人", "owner")) or "值班分发员"
                entry["领取时间"] = now_iso()
                entry["核对时间"] = now_iso()
                entry["核对评审记录ID"] = (review or {}).get("id")
                entry["评审记录编号"] = (review or {}).get("记录编号", entry.get("评审记录编号", ""))
                entry["核对结论版本"] = version or parse_report_scope(entry)[1]
                entry["领取次数"] = int(entry.get("领取次数", 0) or 0) + 1
                append_lifecycle(
                    entry, "已领取/在途",
                    f"由 {entry['领取人']} 领取，送达写入在途",
                    f"核对评审结论 {entry['评审记录编号'] or '（无评审记录，按无阻断处理）'}"
                    f" {entry['核对结论版本']}，当时未驳回",
                )
                return {
                    "ok": True, "entry": entry, "claim_token": token,
                    "review": self._review_brief(review),
                    "message": f"已领取 {entry.get('分发批次')}，送达写入在途，提交时将再次核对 R2 结论",
                }

            # 原子领取：直接按范围执行送达。
            result = self.dispatch(entry_id, ctx)
            if isinstance(result, dict) and result.get("ok"):
                result["message"] = "领取并执行成功：" + result.get("message", "")
            elif isinstance(result, dict):
                result["message"] = "领取入口拒绝该队列项：" + result.get("message", "")
            return result

    def complete(self, entry_id: int, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        """提交在途写入：按提交时刻的评审结论做乐观校验并裁决冲突。"""
        ctx = ctx or {}
        with FLOW_LOCK:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return {"ok": False, "message": f"分发记录 {entry_id} 不存在"}
            if entry.get("status") == "已送达":
                return {
                    "ok": True, "replayed": True, "entry": entry,
                    "delivery_receipt": entry.get("送达回执"),
                    "message": "在途写入已完成，重复提交未重复送达",
                }

            provided_token = first_value(ctx, ("claim_token", "token"))
            if provided_token and entry.get("claim_token") and provided_token != entry["claim_token"]:
                return {
                    "ok": False, "code": "token_mismatch", "conflict": True, "entry": entry,
                    "message": "领取令牌不一致，拒绝提交在途写入",
                }

            entry["提交时间"] = now_iso()
            blocker, review = self._scope_check(entry)
            if blocker is not None:
                receipt_no = entry.get("停止回执编号") or blocker.get("停止回执编号") or ""
                stop_receipt = self._stop_receipt(receipt_no)
                reason = str(blocker.get("驳回原因", "") or "结论已驳回")
                # 提交时驳回已生效：乐观校验失败，在途写入裁决为无效，
                # 但领取/在途/提交等生命周期变更全部保留。
                entry["status"] = "已暂停"
                entry["送达状态"] = "已暂停"
                entry["pending"] = True
                entry["abnormal"] = True
                entry["blocked"] = True
                entry["驳回冲突"] = True
                entry["delivery_valid"] = False
                entry["投递有效性"] = "无效"
                entry["驳回原因"] = reason
                entry["停止回执编号"] = receipt_no or blocker.get("停止回执编号", "")
                _, version, _ = review_scope(blocker)
                entry["阻断结论版本"] = version
                entry["有效性判定依据"] = (
                    f"在途写入提交于 {entry['提交时间']}，此时评审记录 "
                    f"{blocker.get('记录编号', '')}（{version}）已驳回；"
                    f"停止回执 {entry['停止回执编号']}，驳回原因：{reason}"
                )
                append_lifecycle(
                    entry, "冲突裁决：无效",
                    "在途写入提交时评审版次已被驳回，乐观校验失败，投递不生效并暂停",
                    entry["有效性判定依据"],
                )
                return {
                    "ok": False, "code": "review_rejected", "conflict": True,
                    "blocked": True, "entry": entry,
                    "receipt": stop_receipt or {"回执编号": entry["停止回执编号"], "驳回原因": reason},
                    "delivery_valid": False,
                    "message": f"投递冲突：{entry.get('报告编码')} 的在途写入晚于 R2 驳回提交，裁决无效并暂停",
                }

            receipt = self._deliver(entry, review, ctx)
            return {
                "ok": True, "entry": entry, "delivery_receipt": receipt, "receipt": receipt,
                "message": f"在途写入完成，报告已送达 {entry.get('接收方', '')}",
            }

    @staticmethod
    def _review_brief(review: dict[str, Any] | None) -> dict[str, Any] | None:
        if review is None:
            return None
        exp, version, code = review_scope(review)
        return {
            "id": review.get("id"),
            "记录编号": review.get("记录编号", ""),
            "实验编码": exp,
            "报告版次": version,
            "报告编码": code,
            "status": review.get("status", ""),
            "评审结论": review.get("评审结论", ""),
        }

    # ---- 轨迹回查 ----

    def claim_next(self, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        """队列级领取入口：按报告编码/评审范围领取最旧的可办理队列项。"""
        ctx = ctx or {}
        report_code = first_value(ctx, ("报告编码", "report_code"))
        batch = first_value(ctx, ("分发批次", "batch"))
        exp = first_value(ctx, ("实验编码", "exp_code"))
        version = first_value(ctx, ("报告版次", "版次", "version"))
        with FLOW_LOCK:
            candidates = [
                r for r in store.rows(self.MODULE)
                if str(r.get("status", "")) in STOPPABLE_STATUSES
            ]
            if report_code:
                candidates = [r for r in candidates if r.get("报告编码") == report_code]
            if batch:
                candidates = [r for r in candidates if r.get("分发批次") == batch]
            if exp or version:
                def _match_scope(r: dict[str, Any]) -> bool:
                    r_exp, r_ver = parse_report_scope(r)
                    if exp and r_exp.casefold() != exp.casefold():
                        return False
                    if version and r_ver and r_ver != version:
                        return False
                    return True
                candidates = [r for r in candidates if _match_scope(r)]
            candidates.sort(key=lambda r: int(r.get("id", 0) or 0))
            if not candidates:
                return {"ok": False, "message": "当前评审范围内没有待领取的分发队列项"}
            return self.claim(int(candidates[0]["id"]), ctx)

    def trace(self, entry_id: int) -> dict[str, Any]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": f"分发记录 {entry_id} 不存在"}
        blocker, latest = self._scope_check(entry)
        receipt_no = entry.get("停止回执编号") or (blocker or {}).get("停止回执编号", "")
        stop_receipt = self._stop_receipt(receipt_no)
        exp, version = parse_report_scope(entry)
        delivered_receipt = entry.get("送达回执") if isinstance(entry.get("送达回执"), dict) else None
        status = str(entry.get("status", ""))
        if delivered_receipt or status == "已送达":
            validity = "有效"
        elif entry.get("投递有效性"):
            validity = str(entry.get("投递有效性"))
        elif blocker is not None or status == "已暂停":
            validity = "无效/已阻断"
        else:
            validity = "待办理"
        return {
            "ok": True,
            "entry": entry,
            "分发记录": entry,
            "scope": {"实验编码": exp, "报告版次": version},
            "实验编码": exp,
            "报告版次": version,
            "blocked": blocker is not None or status == "已暂停",
            "blocking_review": self._review_brief(blocker),
            "review": self._review_brief(latest),
            "停止回执": stop_receipt,
            "stop_receipt": stop_receipt,
            "送达回执": delivered_receipt,
            "delivery_receipt": delivered_receipt,
            "驳回原因": entry.get("驳回原因", "") or (blocker or {}).get("驳回原因", ""),
            "投递有效性": validity,
            "delivery_valid": validity == "有效",
            "判定依据": entry.get("有效性判定依据", ""),
            "timeline": entry.get("生命周期", []),
        }

    def trace_by_code(self, report_code: str = "", batch: str = "") -> dict[str, Any]:
        row = None
        if report_code:
            row = next((r for r in store.rows(self.MODULE)
                        if str(r.get("报告编码", "")) == report_code), None)
        if row is None and batch:
            row = next((r for r in store.rows(self.MODULE)
                        if str(r.get("分发批次", "")) == batch), None)
        if row is None:
            return {"ok": False, "message": "找不到匹配的分发记录"}
        return self.trace(int(row["id"]))

    # ---- 保留原有批量/联动能力 ----

    def retry_failed(self, entry_id: int) -> dict[str, Any]:
        """重投送达失败批次，支持切换分发渠道。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None or entry.get("status") != "送达失败":
            return {"ok": False, "message": "仅送达失败批次可重试"}
        channel = str(entry.get("分发渠道", "站内信"))
        fallback = {"站内信": "邮件", "邮件": "webhook", "webhook": "站内信"}
        entry["分发渠道"] = fallback.get(channel, "邮件")
        entry["status"] = "排队中"
        entry["pending"] = True
        entry["abnormal"] = False
        entry["重试次数"] = str(int(entry.get("重试次数", "0") or 0) + 1)
        return {"ok": True, "message": f"渠道切换为 {entry['分发渠道']} 并重新排队"}

    def batch_dispatch(self) -> dict[str, Any]:
        """批量分发全部排队中批次（逐条走评审范围核对）。"""
        queued = [r for r in store.rows(self.MODULE) if r.get("status") in STOPPABLE_STATUSES]
        done, failed = 0, 0
        for row in queued:
            result = self.dispatch(int(row.get("id", 0)))
            if result.get("ok"):
                done += 1
            else:
                failed += 1
        return {"ok": True, "message": f"批量分发完成：送达 {done}，失败/暂停 {failed}"}

    def consume_from_report_gen(self, report_code: str) -> dict[str, Any]:
        """读取报告生成器的成品报告信息，校验可分发性。"""
        report = next((r for r in store.rows("report_gen") if r.get("报告编码") == report_code), None)
        if report is None:
            return {"ok": False, "message": f"报告 {report_code} 不存在"}
        return {
            "ok": report.get("status") == "已完成",
            "生成状态": report.get("status", ""),
            "数据窗口": report.get("数据窗口", ""),
            "结论条数": report.get("结论条数", "0"),
        }

    def broadcast_to_reviewers(self, report_code: str, receivers: list[str]) -> dict[str, Any]:
        """把报告广播给评审队列多个接收方，逐条登记分发记录。"""
        if not receivers or not report_code:
            return {"ok": False, "message": "缺少报告编码或接收方列表"}
        rows = store.rows(self.MODULE)
        batch_id = f"RD-BC-{now_iso().replace('-', '').replace(':', '').split('.')[0]}"
        exp, version = parse_report_scope(report_code)
        created: list[dict[str, Any]] = []
        for receiver in receivers:
            row = {
                "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
                "分发批次": batch_id,
                "报告编码": report_code,
                "实验编码": exp,
                "报告版次": version,
                "接收方": receiver,
                "分发渠道": "邮件",
                "送达状态": "排队中",
                "status": "排队中",
                "pending": True,
                "abnormal": False,
            }
            rows.append(row)
            created.append(row)
        return {"ok": True, "entry": created[0] if created else None,
                "message": f"广播批次 {batch_id} 已登记 {len(receivers)} 个接收方"}

    def list_delivered(self, report_code: str) -> list[dict[str, Any]]:
        """列出报告的全部送达记录，供结论评审队列引用。"""
        return [
            {
                "分发批次": r.get("分发批次", ""),
                "接收方": r.get("接收方", ""),
                "送达时间": r.get("送达时间", ""),
                "结论版本": r.get("结论版本", ""),
                "回执编号": (r.get("送达回执") or {}).get("回执编号", "")
                if isinstance(r.get("送达回执"), dict) else "",
            }
            for r in store.rows(self.MODULE)
            if r.get("报告编码") == report_code and r.get("status") == "已送达"
        ]

    def sync_receipt_to_archive(self, report_code: str) -> dict[str, Any]:
        """把送达回执同步到实验归档库的结论摘要。"""
        delivered = [r for r in store.rows(self.MODULE) if r.get("报告编码") == report_code and r.get("status") == "已送达"]
        if not delivered:
            return {"ok": False, "message": "报告无送达记录"}
        archive_rows = store.rows("exp_archive")
        for row in archive_rows:
            if report_code in str(row.get("归档位置", "")):
                row["结论摘要"] = f"{row.get('结论摘要', '')}；已送达 {len(delivered)} 个接收方"
                row["pending"] = True
        return {"ok": True, "message": f"归档摘要已更新送达数 {len(delivered)}"}
