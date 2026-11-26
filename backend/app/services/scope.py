"""评审范围（实验编码 + 报告版次）的精确匹配工具。

短实验编码（如 ``E1``）不能再用子串包含去匹配报告编码——否则 ``E1`` 会错误
命中 ``E10-R1``。这里统一改成：

1. 优先使用行内显式字段（实验编码 / 报告版次）；
2. 否则从报告编码里按非字母数字分隔出的 *完整词段* 解析范围；
3. 实验编码按词段边界精确相等，版次归一化（``r2`` / ``2`` / ``R02`` → ``R2``）
   后精确相等。

同时提供全进程复合操作锁，避免真实并发请求下“驳回”和“在途写入”交叉产生
丢失更新。内存仓库 + 同步路由下，这把锁足以让每个复合流转具备原子性。
"""
from __future__ import annotations

import re
import threading
from datetime import datetime, timezone
from typing import Any

#: 驳回 / 领取 / 送达等复合流转共用的领域锁。
FLOW_LOCK = threading.RLock()

EXP_FIELDS = ("实验编码", "experiment_code", "exp_code", "expCode")
VERSION_FIELDS = (
    "报告版次", "版次", "报告版本", "结论版本", "版本号", "版本",
    "report_version", "version", "rev",
)
REPORT_CODE_FIELDS = ("报告编码", "report_code", "reportCode")
REVIEW_REF_FIELDS = ("评审记录编号", "记录编号", "review_no", "review_id")

#: 还没有真正送达、可以被驳回结论暂停的状态。
STOPPABLE_STATUSES = {"排队中", "待领取", "可领取", "待分发", "queued", "pending"}
#: 已被领取 / 写入正在途中：驳回不能直接覆盖其生命周期，只能记冲突，
#: 由在途写入提交时按提交顺序判定最终有效性。
INFLIGHT_STATUSES = {
    "分发中", "配送中", "送达中", "发送中", "投递中", "写入中",
    "提交中", "处理中", "已领取", "in_flight", "inflight",
}
DELIVERED_STATUSES = {"已送达", "delivered"}
PAUSED_STATUSES = {"已暂停", "已停止", "blocked", "paused"}

_EXP_TOKEN_RE = re.compile(r"^[A-Za-z]{1,6}\d+$")
_VERSION_TOKEN_RE = re.compile(r"^(?:r|v|ver|rev)[.\-_]?\d+$", re.IGNORECASE)
_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9一-鿿]+")
_VERSION_FULL_RE = re.compile(r"^(?:r|v|ver|rev)?[.\-_]?0*(\d+)$", re.IGNORECASE)


def now_iso() -> str:
    """统一的 UTC ISO 时间戳。"""
    return datetime.now(timezone.utc).isoformat()


def first_value(row: dict[str, Any], keys: tuple[str, ...] | list[str]) -> str:
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def norm_version(value: Any) -> str:
    """把版次归一化为 ``R<数字>``；无法识别时返回大写原文。

    兼容 ``r2`` / ``02`` / ``R02`` / ``R2版`` / ``版本 R2`` 等写法。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    match = _VERSION_FULL_RE.fullmatch(text)
    if match:
        return f"R{int(match.group(1))}"
    # 仅承认带 R/V/Ver 前缀的装饰写法（如 “R2版”“版本 R2”），
    # 不把 RD2 这类无关短编码里的数字误判为版次。
    prefixed = re.search(r"(?:r|v|ver|rev)[.\-_ ]?0*(\d+)", text, re.IGNORECASE)
    if prefixed:
        return f"R{int(prefixed.group(1))}"
    return text.upper()


def version_equal(left: Any, right: Any) -> bool:
    nl, nr = norm_version(left), norm_version(right)
    if not nl or not nr:
        return False
    if nl == nr:
        return True
    ml = re.fullmatch(r"R0*(\d+)", nl)
    mr = re.fullmatch(r"R0*(\d+)", nr)
    return bool(ml and mr and ml.group(1) == mr.group(1))


def split_tokens(code: str) -> list[str]:
    return [token for token in _TOKEN_SPLIT_RE.split(str(code or "")) if token]


def exp_in_code(code: str, exp: str) -> bool:
    """实验编码必须作为完整边界出现在报告编码中。

    ``E1`` 不会命中 ``E10-R1``：``E1`` 后面紧跟字母/数字时边界断言失败。
    """
    exp = str(exp or "").strip()
    if not exp:
        return False
    code = str(code or "")
    if code == exp:
        return True
    pattern = r"(?<![A-Za-z0-9])" + re.escape(exp) + r"(?![A-Za-z0-9])"
    return re.search(pattern, code, re.IGNORECASE) is not None


def version_in_code(code: str, version: Any) -> bool:
    target = norm_version(version)
    if not target:
        return False
    return any(version_equal(token, target) for token in split_tokens(code))


def parse_report_scope(row_or_code: dict[str, Any] | str) -> tuple[str, str]:
    """从分发/报告行（或纯报告编码字符串）解析 ``(实验编码, 归一化版次)``。"""
    if isinstance(row_or_code, str):
        row: dict[str, Any] = {"报告编码": row_or_code}
    else:
        row = row_or_code
    exp = first_value(row, EXP_FIELDS)
    version = first_value(row, VERSION_FIELDS)
    code = first_value(row, REPORT_CODE_FIELDS)

    tokens = split_tokens(code)
    if not exp:
        for token in tokens:
            if _EXP_TOKEN_RE.match(token) and not _VERSION_TOKEN_RE.match(token):
                exp = token
                break
    if not version:
        for token in tokens:
            if _VERSION_TOKEN_RE.match(token):
                version = token
                break
    return exp.strip(), norm_version(version)


def review_scope(review: dict[str, Any]) -> tuple[str, str, str]:
    """返回评审记录锁定的 ``(实验编码, 版次, 目标报告编码)``。"""
    exp = first_value(review, EXP_FIELDS)
    version = first_value(review, VERSION_FIELDS)
    report_code = first_value(review, REPORT_CODE_FIELDS)
    if not version and report_code:
        _, version = parse_report_scope(report_code)
    if not report_code and exp and version:
        report_code = f"{exp}-{norm_version(version)}"
    return exp, norm_version(version), report_code


def scope_matches(dist_row: dict[str, Any], review: dict[str, Any]) -> bool:
    """判断一条分发记录是否落在评审记录的精确范围（实验 + 报告版次）内。"""
    exp, version, target_code = review_scope(review)
    code = first_value(dist_row, REPORT_CODE_FIELDS)

    # 1) 评审记录直接指定了报告编码且完全相等，属于权威匹配。
    if target_code and code and target_code == code:
        return True

    dist_exp, dist_version = parse_report_scope(dist_row)

    # 2) 实验编码：显式字段必须相等；否则按完整边界在报告编码中匹配。
    if exp:
        explicit_exp = first_value(dist_row, EXP_FIELDS)
        if explicit_exp:
            if explicit_exp.strip().casefold() != exp.strip().casefold():
                return False
        elif not exp_in_code(code, exp) and not (
            dist_exp and dist_exp.casefold() == exp.casefold()
        ):
            return False

    # 3) 报告版次：评审指定了版次时必须精确对应。
    if version:
        explicit_version = first_value(dist_row, VERSION_FIELDS)
        if explicit_version:
            if not version_equal(explicit_version, version):
                return False
        elif dist_version:
            if dist_version != version and not version_equal(dist_version, version):
                return False
        elif code:
            if not version_in_code(code, version):
                return False
        else:
            return False

    return bool(exp or target_code)


def find_scope_reviews(dist_row: dict[str, Any]) -> list[dict[str, Any]]:
    """延迟导入 store，避免模块初始化循环。"""
    from app.store import store

    return [rv for rv in store.rows("conclusion_review") if scope_matches(dist_row, rv)]


def find_blocking_review(
    dist_row: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """返回 ``(最新的已驳回结论, 同范围最新评审记录)``。"""
    matched = find_scope_reviews(dist_row)
    if not matched:
        return None, None
    latest = max(matched, key=lambda r: int(r.get("id", 0) or 0))
    rejected = [r for r in matched if r.get("status") == "已驳回"]
    if not rejected:
        return None, latest
    blocker = max(rejected, key=lambda r: int(r.get("id", 0) or 0))
    return blocker, latest


def append_lifecycle(row: dict[str, Any], event: str, detail: str, basis: str = "") -> None:
    """在分发记录上追加一条不可变生命周期事件，保留在途写入的全部变更。"""
    timeline = row.setdefault("生命周期", [])
    if isinstance(timeline, list):
        timeline.append({
            "时间": now_iso(),
            "事件": event,
            "说明": detail,
            "依据": basis,
        })
