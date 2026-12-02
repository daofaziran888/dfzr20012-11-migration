"""送审来源协议的纯数据模型。

本模块只处理字典数据，不读写数据库，供启动迁移和领域服务共同使用：

* 从旧建议 / 旧审批的编号与备注回查生成来源；
* 固定一份送审证据清单（扫描命中 + 改写来源）；
* 计算来源指纹，保证同一份有效审批只绑定一组实际收到的来源。

这里刻意不按合同名重新扫描：旧证据只能引用生成时的风险记录及其扫描编号，
不能把部署后的新扫描结果补写成旧证据。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

PROTOCOL = "submission-source/v2"

# 来源状态
SOURCE_RECEIVED = "已接收"
SOURCE_BACKFILLED = "回查补证"
SOURCE_UNVERIFIABLE = "来源无法补证"

# 核验状态
VERIFIED = "已核验"
HISTORICAL = "历史回查（未核验）"
UNVERIFIABLE = "无法核验"

# 结论来源
FROM_SCAN = "扫描命中"
FROM_HISTORY = "历史风险记录回查"
FROM_SUMMARY = "旧方案摘要（未核验）"

QUALITY_RECEIVED = "received"
QUALITY_BACKFILLED = "backfilled"
QUALITY_UNVERIFIABLE = "unverifiable"

_CODE = {
    "replacement": re.compile(r"REPL-\d+"),
    "risk": re.compile(r"RISK-\d+"),
    "scan": re.compile(r"CLAU-\d+"),
    "approval": re.compile(r"APPR-\d+"),
    "evidence": re.compile(r"EVID-\d+", re.IGNORECASE),
}
_SCAN_VERSION = re.compile(r"scan-(?P<id>\d+)")


def first_code(value: Any, prefix: str) -> str:
    """从任意文本里取出第一个形如 ``PREFIX-0001`` 的旧编号。"""
    pattern = _CODE.get(prefix)
    if pattern is None or value is None:
        return ""
    found = pattern.findall(str(value))
    return found[0] if found else ""


def find_by_id(rows: list[dict[str, Any]], entry_id: Any) -> dict[str, Any] | None:
    if entry_id in (None, ""):
        return None
    try:
        wanted = int(entry_id)
    except (TypeError, ValueError):
        return None
    return next((row for row in rows if int(row.get("id", -1)) == wanted), None)


def find_by_code(rows: list[dict[str, Any]], code: str) -> dict[str, Any] | None:
    if not code:
        return None
    return next(
        (row for row in rows if str(row.get("登记编号", "")) == str(code)), None
    )


def resolve_replacement(
    approval: dict[str, Any], replacements: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, str, str]:
    """返回 (建议记录, 建议编号, 回查方式)。"""
    direct = find_by_id(replacements, approval.get("_replacement_id"))
    if direct is not None:
        code = str(direct.get("登记编号") or approval.get("_replacement_code") or "")
        return direct, code, "id"

    code = (
        str(approval.get("_replacement_code") or "")
        or first_code(approval.get("备注说明"), "replacement")
    )
    found = find_by_code(replacements, code)
    if found is not None:
        return found, code, "code"

    return None, code, "missing"


def resolve_risk(
    replacement: dict[str, Any] | None, risks: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, str, str]:
    """返回 (风险记录, 风险编号, 回查方式)。

    只使用建议自身保存的风险引用或旧备注里的风险编号；找不到就是找不到，
    不使用“同合同最新风险”之类的推测。
    """
    if replacement is None:
        return None, "", "missing"

    direct = find_by_id(risks, replacement.get("_risk_id"))
    if direct is not None:
        code = str(
            direct.get("登记编号") or replacement.get("_linked_risk") or ""
        )
        return direct, code, "id"

    code = (
        str(replacement.get("_linked_risk") or "")
        or first_code(replacement.get("备注说明"), "risk")
    )
    found = find_by_code(risks, code)
    if found is not None:
        return found, code, "code"

    return None, code, "missing"


def _code_of(row: dict[str, Any] | None) -> str:
    """记录编号优先；运行时生成的记录没填登记编号时退回生效版本。"""
    if not row:
        return ""
    return str(row.get("登记编号") or row.get("生效版本") or "")


def resolve_scan(
    risk: dict[str, Any] | None, scanners: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, str, str]:
    """返回 (扫描报告, 扫描编号, 回查方式)。

    优先用风险记录里的 ``_scan_id``；旧数据缺这个字段时，只接受风险记录
    ``生效版本`` 中自带的 ``scan-N``，并只在扫描报告主键 N 存在时采用。
    """
    if risk is None:
        return None, "", "missing"

    direct = find_by_id(scanners, risk.get("_scan_id"))
    if direct is not None:
        return direct, _code_of(direct), "id"

    version = str(risk.get("生效版本") or "")
    match = _SCAN_VERSION.fullmatch(version.strip())
    if match:
        found = find_by_id(scanners, match.group("id"))
        if found is not None:
            return found, _code_of(found), "version"

    return None, "", "missing"


def scan_hits(risk: dict[str, Any] | None) -> list[dict[str, Any]]:
    """把生成建议时命中的风险记录固化成可核验的扫描命中。"""
    if risk is None:
        return []
    rule_code = str(risk.get("_rule_id") or "")
    excerpt = str(risk.get("备注说明") or "")
    clause = str(risk.get("涉及条款") or "")
    return [
        {
            "规则编号": rule_code,
            "规则名称": str(risk.get("风险类型") or ""),
            "风险等级": str(risk.get("严重程度") or ""),
            "涉及条款": clause,
            "命中片段": [part for part in (clause, excerpt) if part],
            "命中方式": "规则引擎命中" if rule_code else "历史风险记录",
        }
    ]


def rewrite_sources(
    replacement: dict[str, Any] | None,
    risk: dict[str, Any] | None,
    scan: dict[str, Any] | None,
    *,
    replacement_code: str = "",
    risk_code: str = "",
    scan_code: str = "",
) -> dict[str, Any]:
    """固化成建议实际使用的改写来源；后续新扫描不会改动这里。"""
    replacement = replacement or {}
    risk = risk or {}
    scan = scan or {}
    return {
        "建议编号": str(replacement.get("登记编号") or replacement_code or ""),
        "建议版本": str(replacement.get("生效版本") or ""),
        "原文摘录": str(replacement.get("原文摘录") or ""),
        "风险说明": str(replacement.get("风险说明") or ""),
        "修正方案": str(replacement.get("修正方案") or ""),
        "增补条款": str(replacement.get("增补条款") or ""),
        "风险编号": str(risk.get("登记编号") or risk_code or ""),
        "风险类型": str(risk.get("风险类型") or ""),
        "风险版本": str(risk.get("生效版本") or ""),
        "扫描编号": str(scan.get("登记编号") or scan_code or "")
        or str(scan.get("生效版本") or ""),
    }


def source_fingerprint(
    *,
    approval_code: str,
    replacement_code: str,
    replacement_version: str,
    risk_code: str,
    risk_version: str,
    scan_code: str,
    received_sources: Any = None,
) -> str:
    """来源集合指纹：审批只允许绑定一组实际收到的生成来源。"""
    payload = {
        "审批编号": approval_code,
        "建议编号": replacement_code,
        "建议版本": replacement_version,
        "风险编号": risk_code,
        "风险版本": risk_version,
        "扫描编号": scan_code,
        "实际来源": received_sources if received_sources is not None else [],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def next_version(version: Any) -> str:
    """把 ``v1`` 变成 ``v2``；非标准版本追加 ``-r2``，不覆盖旧版本。"""
    text = str(version or "").strip()
    match = re.fullmatch(r"v(\d+)", text)
    if match:
        return f"v{int(match.group(1)) + 1}"
    return f"{text}-r2" if text else "v2"


_VERSION = re.compile(r"(?:v|scan-v?)?(\d+)")


def version_rank(version: Any) -> tuple[int, str]:
    """给版本排序：``v1 < v2 < v10``；无法解析时按原字符串兜底。"""
    text = str(version or "").strip()
    match = _VERSION.fullmatch(text)
    if match:
        return (int(match.group(1)), text)
    return (-1, text)


def lineage_key(replacement: dict[str, Any] | None, code: str = "") -> str:
    """同一份原建议及其复核重做版本共享一条来源脉络。

    ``_lineage`` 由复核流程显式继承；只有 ``_revises`` 时按被修订的旧编号归并；
    两者都没有就是建议自己的登记编号。编号里的版本后缀会被剥掉，避免
    “REPL-0002-v2” 和 “REPL-0002” 被当成两条来源。
    """
    replacement = replacement or {}
    raw = (
        str(replacement.get("_lineage") or "")
        or str(replacement.get("_revises") or "")
        or str(replacement.get("登记编号") or "")
        or str(code or "")
    )
    return first_code(raw, "replacement") or raw


def approval_lineage(
    approval: dict[str, Any], replacements: list[dict[str, Any]]
) -> tuple[str, dict[str, Any] | None, str]:
    replacement, code, way = resolve_replacement(approval, replacements)
    return lineage_key(replacement, code), replacement, code


def build_manifest(
    approval: dict[str, Any],
    replacement: dict[str, Any] | None,
    risk: dict[str, Any] | None,
    scan: dict[str, Any] | None,
    *,
    evidence_id: int,
    evidence_code: str,
    quality: str,
    replacement_code: str = "",
    risk_code: str = "",
    scan_code: str = "",
    received_sources: Any = None,
    restored_from: str = "",
) -> dict[str, Any]:
    """生成不可变送审证据清单。

    ``quality`` 只有三种：
    ``received`` 表示送审时实际收到并保存了完整来源；
    ``backfilled`` 表示按旧编号回查历史记录，结论可用但不得标成已核验；
    ``unverifiable`` 表示来源无法补证，只能保留旧摘要供回查。
    """
    replacement_code = replacement_code or str((replacement or {}).get("登记编号") or "")
    risk_code = risk_code or str((risk or {}).get("登记编号") or "")
    scan_code = scan_code or str((scan or {}).get("登记编号") or "")
    replacement_version = (
        str(approval.get("_replacement_version") or "")
        or str((replacement or {}).get("生效版本") or "")
    )
    risk_version = str((risk or {}).get("生效版本") or "")
    approval_code = str(approval.get("登记编号") or "")
    summary = (
        str((replacement or {}).get("修正方案") or "")
        or _summary_from_note(approval.get("备注说明"))
    )

    if quality == QUALITY_RECEIVED and risk is not None:
        source_state = SOURCE_RECEIVED
        verify_state = VERIFIED
        conclusion = FROM_SCAN
        summary_state = "随扫描来源一并接收"
    elif quality == QUALITY_BACKFILLED and risk is not None:
        source_state = SOURCE_BACKFILLED
        verify_state = HISTORICAL
        conclusion = FROM_HISTORY
        summary_state = "原建议摘要（未核验）"
    else:
        quality = QUALITY_UNVERIFIABLE
        source_state = SOURCE_UNVERIFIABLE
        verify_state = UNVERIFIABLE
        conclusion = FROM_SUMMARY
        summary_state = "原建议摘要（未核验）"
        summary = summary or "旧审批只留下建议编号和方案摘要，未能回查扫描来源"

    if received_sources and quality == QUALITY_RECEIVED:
        # 审批实际收到的一组来源优先：结论来自那一组扫描命中。
        conclusion = FROM_SCAN

    hits = scan_hits(risk if quality != QUALITY_UNVERIFIABLE else None)
    rewrite = rewrite_sources(
        replacement,
        risk if quality != QUALITY_UNVERIFIABLE else None,
        scan if quality != QUALITY_UNVERIFIABLE else None,
        replacement_code=replacement_code,
        risk_code=risk_code,
        scan_code=scan_code,
    )
    fingerprint = source_fingerprint(
        approval_code=approval_code,
        replacement_code=replacement_code,
        replacement_version=replacement_version,
        risk_code=risk_code if quality != QUALITY_UNVERIFIABLE else "",
        risk_version=risk_version if quality != QUALITY_UNVERIFIABLE else "",
        scan_code=scan_code if quality != QUALITY_UNVERIFIABLE else "",
        received_sources=received_sources,
    )

    if verify_state == VERIFIED:
        status, pending = "已确认", False
    else:
        # 历史回查和无法补证的来源都只到“待确认”：可以回查旧结论，
        # 但在审批人核对前不能当作已核验证据。
        status, pending = "待确认", True

    note_parts = [
        f"审批 {approval_code or '—'} 的送审来源已固定",
        f"来源状态：{source_state}",
        f"核验状态：{verify_state}",
    ]
    if restored_from:
        note_parts.append(f"由旧回执 {restored_from} 恢复")
    if verify_state != VERIFIED:
        note_parts.append("历史结论仅可回查，未按新扫描补写")

    return {
        "id": evidence_id,
        "登记编号": evidence_code,
        "审批编号": approval_code,
        "建议编号": replacement_code,
        "建议版本": replacement_version,
        "风险编号": risk_code if quality != QUALITY_UNVERIFIABLE else "",
        "风险版本": risk_version if quality != QUALITY_UNVERIFIABLE else "",
        "扫描编号": scan_code if quality != QUALITY_UNVERIFIABLE else "",
        "来源状态": source_state,
        "核验状态": verify_state,
        "结论来源": conclusion,
        "方案摘要": summary,
        "摘要核验": summary_state,
        "扫描命中": hits,
        "改写来源": rewrite,
        "接收时间": str(approval.get("审批时间") or ""),
        "送审来源协议": PROTOCOL,
        "负责人": str(approval.get("负责人") or ""),
        "生效版本": replacement_version,
        "备注说明": "；".join(note_parts),
        "status": status,
        "pending": pending,
        "abnormal": False,
        "_approval_id": approval.get("id"),
        "_approval_code": approval_code,
        "_replacement_id": (replacement or {}).get("id"),
        "_replacement_code": replacement_code,
        "_risk_id": (risk or {}).get("id") if quality != QUALITY_UNVERIFIABLE else None,
        "_scan_id": (scan or {}).get("id") if quality != QUALITY_UNVERIFIABLE else None,
        "_evidence_kind": quality,
        "_source_fingerprint": fingerprint,
        "_received_sources": received_sources or [],
        "_restored_from": restored_from,
    }


def received_sources_for(
    replacement: dict[str, Any] | None,
    risk: dict[str, Any] | None,
    scan: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """送审时实际一并收到的一组生成来源；用于固定审批绑定，不参与后续补证。"""
    replacement = replacement or {}
    risk = risk or {}
    scan = scan or {}
    return [
        {
            "类型": "扫描命中",
            "扫描编号": _code_of(scan),
            "风险编号": str(risk.get("登记编号") or ""),
            "风险版本": str(risk.get("生效版本") or ""),
            "规则编号": str(risk.get("_rule_id") or ""),
            "建议编号": str(replacement.get("登记编号") or ""),
            "建议版本": str(replacement.get("生效版本") or ""),
        }
    ]


def _summary_from_note(note: Any) -> str:
    """旧审批备注里只有“修正方案：...”时把它作为未核验摘要保留。"""
    text = str(note or "")
    for marker in ("修正方案：", "修正方案:", "方案摘要：", "方案摘要:"):
        if marker in text:
            return text.split(marker, 1)[1].split("\n", 1)[0].strip()
    return ""
