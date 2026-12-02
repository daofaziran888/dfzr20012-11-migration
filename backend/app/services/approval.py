"""审批流程领域服务：按送审证据清单核对来源，通过后由签章管理承接同一批准范围。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.evidence import EvidenceService
from app.store import store


class ApprovalService(BaseModuleService):
    MODULE = "approval"
    ENTITY = "审批节点"
    OPERATION_TERM = "审批通过"
    LIST_FIELDS = [
        "审批人", "审批意见", "审批时间", "流转状态", "登记编号", "负责人",
        "生效版本", "备注说明", "送审证据清单", "来源核验",
    ]
    REQUIRED_FIELDS = ["审批人", "审批意见", "审批时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "审批通过": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "核对送审证据": "已确认",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """审批动作入口：证据核对和审批通过走专用流程，其余交给基类。"""
        if action == "核对送审证据":
            return self._review(entry_id)
        if action == "审批通过":
            return self._approve(entry_id)
        with store.edit(self.MODULE):
            return super()._run_action(entry_id, action)

    # ---------------------------------------------------------
    # 审批人核对送审证据清单
    # ---------------------------------------------------------
    def _review(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        approval = store.find(self.MODULE, entry_id)
        if approval is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        try:
            manifest = self._evidence().ensure_binding(approval)
        except ValueError as error:
            return approval, str(error)
        if manifest is None:
            return approval, "该审批还没有送审证据清单，无法核对"

        reviewed, message = self._evidence().review(manifest["id"])
        if reviewed is None:
            return approval, message
        if reviewed.get("status") != "已确认":
            return approval, message

        with store.edit(self.MODULE):
            target = store.find(self.MODULE, entry_id)
            if target is not None:
                _bind_evidence(target, reviewed)
                if target.get("status") != "已确认":
                    target["流转状态"] = "送审证据已核对"
        return store.find(self.MODULE, entry_id), message

    # ---------------------------------------------------------
    # 审批通过：签章承接同一批准范围
    # ---------------------------------------------------------
    def _approve(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        approval = store.find(self.MODULE, entry_id)
        if approval is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if approval.get("status") == "已撤回":
            return None, "已撤回的审批不能再通过"
        if not approval.get("_effective", True) or approval.get("_record_state") in (
            "未生效", "来源不完整（未生效）",
        ):
            return None, "审批与其他版本存在责任范围冲突，需先合并后再通过"

        evidence = self._evidence()
        try:
            manifest = evidence.ensure_binding(approval)
        except ValueError as error:
            return None, str(error)
        if manifest is None:
            return None, "无法为审批生成送审证据清单"

        # 审批依据清单核对建议里使用的风险版本，核对未过就不能通过。
        if manifest.get("status") != "已确认":
            reviewed, message = evidence.review(manifest["id"])
            if reviewed is None or reviewed.get("status") != "已确认":
                return None, message or "送审证据清单尚未核对，不能通过"
            manifest = reviewed
        if manifest.get("_evidence_kind") == "unverifiable":
            return None, (
                "来源无法补证，审批不能把旧摘要当作已核验证据；"
                "请回查历史结论或重新送审来源"
            )
        if not manifest.get("_effective", True):
            return None, "送审证据清单已失效，不能通过"

        flow = "已审批" if manifest.get("核验状态") == "已核验" else "已审批（历史回查）"
        with store.edit(self.MODULE):
            target = store.find(self.MODULE, entry_id)
            if target is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            _bind_evidence(target, manifest)
            target["status"] = "已确认"
            target["pending"] = False
            target["abnormal"] = False
            target["流转状态"] = flow

        # 跨模块写入放在审批事务提交之后，避免两个模块各持一个写锁。
        stamp, stamp_msg = evidence.create_stamp_for_approval(approval, manifest)
        if stamp is None:
            return None, stamp_msg
        self._record_stamp_state(entry_id, stamp)
        return store.find(self.MODULE, entry_id), f"审批已通过；{stamp_msg}"

    def _record_stamp_state(self, entry_id: int, stamp: dict[str, Any]) -> None:
        """签章承接写回审批，但不动另一版本审批已经写下的结论。"""
        with store.edit(self.MODULE):
            target = store.find(self.MODULE, entry_id)
            if target is None:
                return
            if target.get("_stamp_code") and target["_stamp_code"] != stamp.get(
                "登记编号"
            ):
                return
            target["_stamp_code"] = stamp.get("登记编号", "")
            target["_stamp_state"] = "已承接"

    # ---------------------------------------------------------
    # 恢复与查询
    # ---------------------------------------------------------
    def restore(
        self,
        approval_id: int,
        *,
        receipt_code: str = "",
        received_sources: Any = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """从旧通知恢复尚未结案的审批：不重复签章、不覆盖另一版本确认。"""
        return self._evidence().restore(
            approval_id,
            received_sources=received_sources,
            receipt_code=receipt_code,
        )

    def evidence_trail(self, approval_id: int) -> dict[str, Any]:
        """重新打开签章申请页面时的核对视图：旧审批、原建议、实际交给签章的来源。"""
        approval = store.find(self.MODULE, approval_id)
        if approval is None:
            return {"审批编号": "", "送审证据清单": [], "签章申请": []}
        code = str(approval.get("登记编号") or "")
        manifests = [row for row in store.rows("evidence") if row.get("审批编号") == code]
        stamps = [
            row for row in store.rows("stamp")
            if row.get("_approval_id") == approval_id
            or str(row.get("审批单号") or "") == code
        ]
        return {
            "审批编号": code,
            "审批版本": approval.get("_replacement_version", ""),
            "建议编号": approval.get("_replacement_code", ""),
            "审批状态": approval.get("status", ""),
            "生效状态": approval.get("_record_state", "有效"),
            "送审证据清单": manifests,
            "签章申请": stamps,
            "签章数量": len(stamps),
            "重复签章": len(stamps) > 1,
            "恢复状态": approval.get("_stamp_state", ""),
            "冲突对象": approval.get("_conflict_with", ""),
        }

    def get_approval_chain(self, replacement_id: int) -> list[dict[str, Any]]:
        """获取某个修正建议的审批流转链。"""
        rows = store.rows(self.MODULE)
        return sorted(
            [row for row in rows if row.get("_replacement_id") == replacement_id],
            key=lambda r: r.get("id", 0),
        )

    def _evidence(self) -> EvidenceService:
        from app.services import service_for

        service = service_for("evidence")
        assert isinstance(service, EvidenceService)
        return service


def _bind_evidence(approval: dict[str, Any], manifest: dict[str, Any]) -> None:
    approval["送审证据清单"] = manifest.get("登记编号", "")
    approval["来源核验"] = manifest.get("核验状态", "")
    approval["_manifest_code"] = manifest.get("登记编号", "")
    approval["_manifest_fingerprint"] = manifest.get("_source_fingerprint", "")
