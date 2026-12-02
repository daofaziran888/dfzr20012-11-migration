"""签章管理领域服务：审批通过后承接同一批准范围，并核对清单来源。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class StampService(BaseModuleService):
    MODULE = "stamp"
    ENTITY = "签章记录"
    OPERATION_TERM = "登记用章"
    LIST_FIELDS = [
        "签章类型", "用章时间", "用章人员", "审批单号", "登记编号", "负责人",
        "生效版本", "备注说明", "送审证据清单",
    ]
    REQUIRED_FIELDS = ["签章类型", "用章时间", "用章人员"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记用章": "已确认", "确认登记": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def get_stamps_by_approval(self, approval_code: str) -> list[dict[str, Any]]:
        """获取某审批单号下的所有签章记录。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if str(row.get("审批单号") or "") == approval_code
        ]

    def get_pending_stamps(self) -> list[dict[str, Any]]:
        """获取所有待签章的记录。"""
        rows = store.rows(self.MODULE)
        return [row for row in rows if row.get("pending")]

    def check_source(self, stamp_id: int) -> dict[str, Any] | None:
        """重新打开签章申请页面：核对审批范围与清单来源是否一致。"""
        stamp = store.find(self.MODULE, stamp_id)
        if stamp is None:
            return None
        manifest = next(
            (
                row for row in store.rows("evidence")
                if row.get("登记编号") == stamp.get("_manifest_code")
            ),
            None,
        )
        approval = next(
            (
                row for row in store.rows("approval")
                if row.get("id") == stamp.get("_approval_id")
                or str(row.get("登记编号") or "") == str(stamp.get("审批单号") or "")
            ),
            None,
        )
        problems: list[str] = []
        if approval is None:
            problems.append("找不到对应审批")
        elif not stamp.get("_manifest_code"):
            # 旧凭据如果没有清单，就没有可核对的来源，不能当成已关联。
            problems.append("签章申请未关联送审证据清单")
        elif str(approval.get("_evidence_code") or "") != str(
            stamp.get("_manifest_code")
        ):
            problems.append("签章申请关联的清单与审批绑定的清单不一致")
        if manifest is not None:
            if str(manifest.get("建议版本") or "") != str(stamp.get("生效版本") or ""):
                problems.append("签章版本与清单的建议版本不一致")
            if str(manifest.get("_source_fingerprint") or "") != str(
                stamp.get("_source_fingerprint") or ""
            ):
                problems.append("签章来源指纹与清单不一致")
        elif stamp.get("_manifest_code"):
            problems.append("清单不存在")
        return {
            "签章编号": stamp.get("登记编号", ""),
            "审批单号": stamp.get("审批单号", ""),
            "送审证据清单": stamp.get("_manifest_code", ""),
            "原建议编号": stamp.get("_replacement_code", ""),
            "清单建议版本": (manifest or {}).get("建议版本", ""),
            "签章生效版本": stamp.get("生效版本", ""),
            "风险版本": (manifest or {}).get("风险版本", ""),
            "来源状态": (manifest or {}).get("来源状态", ""),
            "核验状态": (manifest or {}).get("核验状态", ""),
            "恢复来源": stamp.get("_restored_from", ""),
            "核对结果": "通过" if not problems else "；".join(problems),
            "问题": problems,
        }
