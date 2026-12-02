"""修正建议领域服务：采纳建议后触发审批流程，并固定送审来源的绑定。

送审只把内部建议编号和方案摘要交给审批是不够的：审批人还要能从旧通知
回到生成这份建议时的风险记录和扫描命中。因此采纳时把来源写入审批记录，
后续复核重做也不会覆盖旧审批的绑定。
"""
from __future__ import annotations

from typing import Any

from app.evidence_model import (
    PROTOCOL,
    first_code,
    lineage_key,
    next_version,
    received_sources_for,
    resolve_risk,
    resolve_scan,
    source_fingerprint,
)
from app.services.base import BaseModuleService
from app.store import store


class ReplacementService(BaseModuleService):
    MODULE = "replacement"
    ENTITY = "建议条目"
    OPERATION_TERM = "采纳建议"
    LIST_FIELDS = [
        "原文摘录", "风险说明", "修正方案", "增补条款", "登记编号", "负责人",
        "生效版本", "备注说明", "来源建议",
    ]
    REQUIRED_FIELDS = ["原文摘录", "风险说明", "修正方案"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "采纳建议": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "复核重做": "草稿",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """采纳建议建审批节点；复核重做只创建新版本，不覆盖旧审批。"""
        if action == "复核重做":
            return self._redo(entry_id)
        with store.edit(self.MODULE):
            entry, msg = super()._run_action(entry_id, action)
        # 跨模块写入必须在建议事务提交之后。
        if entry and action == "采纳建议":
            self._create_approval_node(entry)
        return entry, msg

    # ---------------------------------------------------------
    # 送审来源
    # ---------------------------------------------------------
    def build_submission_sources(
        self, replacement: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None, str]:
        """返回 (实际来源, 风险记录, 扫描报告, 来源级别)。

        只引用建议生成时记录的风险；找不到就返回空，不按合同名重新扫描。
        来源级别：``received`` 表示建议与风险/扫描是直接引用，算实际收到；
        ``backfilled`` 表示只能靠旧编号回查，结论可用但不得标成已核验。
        """
        risks = store.rows("risk_entry")
        risks_by_id = {row.get("id"): row for row in risks}
        scan_by_id = {
            row.get("id"): row for row in store.rows("clause_scanner")
        }
        direct = replacement.get("_risk_id") in risks_by_id
        risk, _, risk_way = resolve_risk(replacement, risks)
        scan, scan_code, _ = resolve_scan(risk, store.rows("clause_scanner")) if risk else (
            None, "", "missing"
        )
        if risk is None:
            return [], None, None, "unverifiable"
        # 扫描报告是建议/风险链上直接引用到的才算“实际收到”。
        received = direct and scan is not None
        quality = "received" if received else "backfilled"
        return received_sources_for(replacement, risk, scan), risk, scan, quality

    def _create_approval_node(self, replacement: dict[str, Any]) -> None:
        """为采纳的修正建议创建审批节点，并把送审来源一并固定到审批上。"""
        sources, risk, scan, quality = self.build_submission_sources(replacement)
        with store.edit("approval"):
            approval_rows = store.rows("approval")
            max_id = max((int(row.get("id", 0)) for row in approval_rows), default=0) + 1
            code = f"APPR-{max_id:04d}"
            record = {
                "id": max_id,
                "审批人": replacement.get("负责人", ""),
                "审批意见": "",
                "审批时间": "",
                "流转状态": "待审批",
                "登记编号": code,
                "负责人": replacement.get("负责人", ""),
                "生效版本": replacement.get("生效版本", ""),
                "备注说明": f"修正建议「{replacement.get('登记编号', '')}」已采纳，待审批\n"
                           f"修正方案：{replacement.get('修正方案', '')}",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
                "_replacement_id": replacement.get("id"),
                "_replacement_code": replacement.get("登记编号", ""),
                "_replacement_version": replacement.get("生效版本", ""),
                "_lineage": lineage_key(replacement),
                "_source_protocol": PROTOCOL,
                "_received_sources": sources,
                "_received_quality": quality,
                "_risk_code": (risk or {}).get("登记编号", ""),
                "_scan_code": (scan or {}).get("登记编号", ""),
                "_effective": True,
                "_record_state": "有效",
            }
            if sources:
                record["_source_fingerprint"] = source_fingerprint(
                    approval_code=code,
                    replacement_code=str(replacement.get("登记编号") or ""),
                    replacement_version=str(replacement.get("生效版本") or ""),
                    risk_code=str((risk or {}).get("登记编号") or ""),
                    risk_version=str((risk or {}).get("生效版本") or ""),
                    scan_code=str((scan or {}).get("登记编号") or ""),
                    received_sources=sources,
                )
            approval_rows.append(record)

    # ---------------------------------------------------------
    # 复核重做
    # ---------------------------------------------------------
    def _redo(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """扫描后复核重做：新建议沿用原编号脉络，生成独立新版本。"""
        source = store.find(self.MODULE, entry_id)
        if source is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        lineage = lineage_key(source)
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            source = next((row for row in rows if row["id"] == entry_id), None)
            if source is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            base_code = first_code(source.get("登记编号"), "replacement")
            next_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
            risk, _, _ = resolve_risk(source, store.rows("risk_entry"))
            scan, _, _ = resolve_scan(risk, store.rows("clause_scanner")) if risk else (
                None, "", "missing"
            )
            version = next_version(
                source.get("_revision_version") or source.get("生效版本")
            )
            record = {
                "id": next_id,
                "原文摘录": source.get("原文摘录", ""),
                "风险说明": source.get("风险说明", ""),
                "修正方案": source.get("修正方案", ""),
                "增补条款": source.get("增补条款", ""),
                "登记编号": f"{base_code}-v{version.lstrip('v')}" if base_code else f"REPL-{next_id:04d}",
                "负责人": source.get("负责人", ""),
                "生效版本": version,
                "备注说明": (
                    f"由建议 {source.get('登记编号', '')} 复核重做\n"
                    f"沿用原风险来源 {source.get('_linked_risk', '')}"
                ),
                "status": "草稿",
                "pending": True,
                "abnormal": source.get("abnormal", False),
                "_lineage": lineage,
                "_revises": str(source.get("id")),
                "_revision_version": version,
                "_risk_id": source.get("_risk_id"),
                "_linked_risk": str((risk or {}).get("登记编号") or source.get("_linked_risk", "")),
                "_scan_id": (scan or {}).get("id"),
                "来源建议": str(source.get("登记编号", "")),
            }
            rows.append(record)
        return record, f"已复核重做为新版本 {record['登记编号']}，原审批不受影响"

    def get_suggestions_for_contract(self, contract_name: str) -> list[dict[str, Any]]:
        """获取指定合同的所有修正建议。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if contract_name in str(row.get("原文摘录", ""))
        ]
