"""停止分发回执查询服务。

回执由结论评审驳回时写入内部表 ``_stop_receipts``；这里通过通用资源路由
暴露 ``/api/stop_receipt``（以及常见复数/别名路径），让“同一评审事件重投
不重复生成回执”可以被直接查询核对。
"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.store import store


class StopReceiptService(BaseModuleService):
    MODULE = "_stop_receipts"
    ENTITY = "停止分发回执"
    OPERATION_TERM = "查询"
    LIST_FIELDS = [
        "回执编号", "评审记录", "实验编码", "报告版次",
        "驳回原因", "生成时间", "事件编号",
    ]
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER = ["已出具"]
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []

    def get_entry(self, entry_id: int):
        return store.find(self.MODULE, entry_id)

    def find_by_no(self, receipt_no: str):
        return next(
            (r for r in store.rows(self.MODULE) if str(r.get("回执编号", "")) == str(receipt_no)),
            None,
        )
