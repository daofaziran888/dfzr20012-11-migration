"""条款扫描领域服务：集成规则引擎，扫描合同时自动关联风险记录和审查规则。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.rule_engine import scan_clause, calculate_overall_risk, get_enabled_rules
from app.store import store


class ClauseScannerService(BaseModuleService):
    MODULE = "clause_scanner"
    ENTITY = "扫描报告"
    OPERATION_TERM = "确认扫描"
    LIST_FIELDS = ["被扫合同", "扫描范围", "扫描结果", "风险等级", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["被扫合同", "扫描范围", "扫描结果"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认扫描": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is None:
            return None, missing

        # 自动执行扫描：根据「扫描结果」字段中的条款内容执行规则匹配
        clause_text = str(values.get("扫描结果", ""))
        contract_name = str(values.get("被扫合同", ""))

        if clause_text and clause_text != "—":
            # 调用规则引擎进行扫描
            findings = scan_clause(clause_text)
            risk_summary = calculate_overall_risk(findings)

            # 更新扫描报告
            entry["扫描结果"] = f"共发现{len(findings)}项风险"
            entry["风险等级"] = risk_summary["overall_risk"]
            entry["备注说明"] = (
                f"扫描完成：高风险{risk_summary['high_count']}项、"
                f"中风险{risk_summary['medium_count']}项、"
                f"低风险{risk_summary['low_count']}项"
            )

            entry["_findings"] = findings
            entry["_risk_summary"] = risk_summary
            if not entry.get("生效版本"):
                entry["生效版本"] = f"scan-{entry['id']}"

            # 延迟写入风险记录（在 edit 上下文外单独处理）
            entry["_pending_risk_entries"] = {
                "contract_name": contract_name,
                "scan_id": entry["id"],
                "findings": findings,
            }

        return entry, []

    def scan_contract(self, contract_name: str, clause_text: str) -> dict[str, Any]:
        """对指定合同执行条款扫描，返回扫描结果和风险发现。"""
        findings = scan_clause(clause_text)
        risk_summary = calculate_overall_risk(findings)

        # 保存扫描报告 - 将实际条款文本传入供 _create_entry 处理
        values = {
            "被扫合同": contract_name,
            "扫描范围": "全部条款",
            "扫描结果": clause_text,
        }
        entry_result, missing = self.create_entry(values)
        scan_result = entry_result if entry_result else {}
        scan_id = 0
        if scan_result and isinstance(scan_result, dict):
            scan_id = scan_result.get("id", 0)
            scan_result["风险等级"] = risk_summary["overall_risk"]
            scan_result["findings"] = [{
                "rule_name": f["rule_name"],
                "risk_level": f["risk_level"],
                "category": f["risk_category"],
                "suggestion": f["suggestion"],
                "resolution": f["resolution"],
                "excerpts": f["matched_excerpts"],
            } for f in findings]

        # 写入风险记录到 risk_entry 模块
        if findings and scan_id > 0:
            self._auto_create_risk_entries(contract_name, scan_id, findings)

        return {
            "scan_id": scan_id,
            "contract_name": contract_name,
            "risk_summary": risk_summary,
            "findings_count": len(findings),
            "findings": findings,
            "enabled_rules_count": len(get_enabled_rules()),
        }

    def _auto_create_risk_entries(
        self, contract_name: str, scan_id: int, findings: list[dict[str, Any]]
    ) -> None:
        """自动将扫描发现的每项风险写入 risk_entry 模块。"""
        with store.edit("risk_entry"):
            risk_rows = store.rows("risk_entry")
            max_id = max((int(row.get("id", 0)) for row in risk_rows), default=0)

            for finding in findings:
                max_id += 1
                risk_record = {
                    "id": max_id,
                    "风险类型": finding["rule_name"],
                    "涉及条款": contract_name,
                    "严重程度": finding["risk_level"],
                    "处置状态": "待处置",
                    "登记编号": f"RISK-{max_id:04d}",
                    "负责人": "系统自动",
                    "生效版本": f"scan-{scan_id}",
                    "备注说明": f"扫描发现：{finding['suggestion'][:50]}...",
                    "status": "草稿",
                    "pending": True,
                    "abnormal": finding["risk_level"] == "高风险",
                    "_scan_id": scan_id,
                    "_rule_id": finding["rule_id"],
                    "_resolution": finding["resolution"],
                }
                risk_rows.append(risk_record)
