"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    # 领域动作会回传回执、幂等标记等扩展字段，允许透传给调用方。
    model_config = ConfigDict(extra="allow")

    ok: bool
    message: str
    entry: dict[str, Any] | None = None
    receipt: dict[str, Any] | None = None
    data: dict[str, Any] | None = None
    replayed: bool | None = None
    code: str | None = None


class EntryPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    # 驳回原因、幂等事件号、领取令牌等都放在动作上下文里，未显式声明的
    # 中文字段（如 ``驳回原因``）也保留下来交给领域服务解析。
    model_config = ConfigDict(extra="allow")

    action: str
    remark: str | None = None
    reason: str | None = None
    comment: str | None = None
    event_id: str | None = None
    idempotency_key: str | None = None
    claim_token: str | None = None
