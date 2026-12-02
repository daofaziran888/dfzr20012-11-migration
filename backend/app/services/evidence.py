"""送审证据清单领域服务：把建议实际用到的生成来源交给审批核对。

三件事只在这里做：
* ``ensure_binding``：为审批固定一份清单（同一审批永远同一份，来源集合不再追加）；
* ``review``：审批人对照清单核对风险版本与扫描命中，确认后清单才变成“已确认”；
* ``restore``：从旧通知恢复尚未结案的审批，恢复只有幂等一次，不重复签章。

来源无法补证时只保留旧摘要并标为“未核验”，绝不把旧摘要冒充扫描推断证据，
也不会把部署后的新扫描补写成旧证据。
"""
from __future__ import annotations

from typing import Any

from app.evidence_model import (
    PROTOCOL,
    QUALITY_BACKFILLED,
    QUALITY_RECEIVED,
    QUALITY_UNVERIFIABLE,
    approval_lineage,
    build_manifest,
    find_by_id,
    resolve_risk,
    resolve_scan,
    source_fingerprint,
)
from app.services.base import BaseModuleService
from app.store import store


class EvidenceService(BaseModuleService):
    MODULE = "evidence"
    ENTITY = "送审证据清单"
    OPERATION_TERM = "核对送审证据"
    LIST_FIELDS = [
        "审批编号", "建议编号", "风险编号", "扫描编号",
        "来源状态", "核验状态", "方案摘要", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["审批编号", "建议编号"]
    STATUS_ORDER = ["待确认", "已确认"]
    ACTION_RULES = {"核对送审证据": "已确认", "提交确认": "待确认"}
    NEGATIVE_ACTIONS = []

    # ---------------------------------------------------------
    # 生成与绑定
    # ---------------------------------------------------------
    def ensure_binding(
        self, approval: dict[str, Any], *, received_sources: Any = None
    ) -> dict[str, Any] | None:
        """返回该审批固定绑定的清单；没有就生成一份并落库。

        同一审批只生成一次。清单一旦生成，来源字段不再被新扫描或新提交改动。
        ``received_sources`` 只有调用方明确拿到“审批已收到的一组来源”时才传；
        传了就必须与审批记录的来源指纹一致，否则拒绝改绑。
        """
        existing = self.manifest_for_approval(approval.get("id"))
        if existing is not None:
            if received_sources:
                self._receive_into(existing, approval, received_sources)
            return existing

        manifest = self._build_for_approval(
            approval, received_sources=list(received_sources or [])
        )
        if manifest is None:
            return None
        if received_sources:
            expected = source_fingerprint(
                approval_code=str(approval.get("登记编号") or ""),
                replacement_code=str(manifest.get("建议编号") or ""),
                replacement_version=str(manifest.get("建议版本") or ""),
                risk_code=str(manifest.get("风险编号") or ""),
                risk_version=str(manifest.get("风险版本") or ""),
                scan_code=str(manifest.get("扫描编号") or ""),
                received_sources=list(received_sources),
            )
            if expected != manifest.get("_source_fingerprint"):
                raise ValueError("收到来源与清单记录的生成来源不一致，不能替换")
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            manifest["id"] = self._next_id(rows)
            manifest["登记编号"] = self._code(manifest["id"])
            rows.append(manifest)
        return store.find(self.MODULE, manifest["id"])

    def _build_for_approval(
        self,
        approval: dict[str, Any],
        *,
        received_sources: Any,
    ) -> dict[str, Any] | None:
        replacements = store.rows("replacement")
        risks = store.rows("risk_entry")
        scanners = store.rows("clause_scanner")

        lineage, replacement, replacement_code = approval_lineage(approval, replacements)
        replacement_way = (
            "id" if replacement is not None
            and replacement.get("id") == approval.get("_replacement_id")
            else ("code" if replacement is not None else "missing")
        )
        risk, risk_code, risk_way = resolve_risk(replacement, risks)
        scan, scan_code, _ = resolve_scan(risk, scanners)

        if risk is None:
            quality = QUALITY_UNVERIFIABLE
        elif received_sources:
            quality = (
                QUALITY_BACKFILLED
                if str(approval.get("_received_quality") or "") == QUALITY_BACKFILLED
                else QUALITY_RECEIVED
            )
        elif risk_way == "id" and scan is not None:
            quality = QUALITY_RECEIVED
        else:
            quality = QUALITY_BACKFILLED

        evidence_rows = store.rows(self.MODULE)
        next_id = self._next_id(evidence_rows)

        manifest = build_manifest(
            approval,
            replacement,
            risk,
            scan,
            evidence_id=next_id,
            evidence_code=self._code(next_id),
            quality=quality,
            replacement_code=replacement_code,
            risk_code=risk_code,
            scan_code=scan_code,
            received_sources=received_sources,
        )
        if received_sources and quality == QUALITY_RECEIVED and risk is not None:
            # 实际收到来源时，清单必须能对上审批预先记录的来源指纹。
            expected = source_fingerprint(
                approval_code=str(approval.get("登记编号") or ""),
                replacement_code=str(manifest.get("建议编号") or ""),
                replacement_version=str(manifest.get("建议版本") or ""),
                risk_code=str(manifest.get("风险编号") or ""),
                risk_version=str(manifest.get("风险版本") or ""),
                scan_code=str(manifest.get("扫描编号") or ""),
                received_sources=list(received_sources),
            )
            if expected != manifest.get("_source_fingerprint"):
                raise ValueError("收到来源与清单记录的生成来源不一致，不能替换")
        manifest["_lineage"] = lineage
        manifest.setdefault("生效", "是")
        manifest.setdefault("替代审批编号", "")
        return manifest

    def _receive_into(
        self, manifest: dict[str, Any], approval: dict[str, Any], sources: Any
    ) -> None:
        """同一份有效审批只能绑定实际收到的一组来源，重复提交不再追加。"""
        if manifest.get("_evidence_kind") != QUALITY_RECEIVED:
            raise ValueError(
                "该清单按历史记录回查生成，不能改写成已接收来源；"
                "请保持历史结论只能回查"
            )
        delivered = list(manifest.get("_received_sources") or [])
        if delivered:
            if list(sources) != delivered:
                raise ValueError("该审批的送审来源已固定，不能改绑另一组生成来源")
            return
        expected_rule = str(
            (manifest.get("扫描命中") or [{}])[0].get("规则编号") or ""
        )
        for source in sources:
            same = (
                str(source.get("扫描编号") or "") == str(manifest.get("扫描编号") or "")
                and str(source.get("风险编号") or "") == str(manifest.get("风险编号") or "")
                and str(source.get("风险版本") or "") == str(manifest.get("风险版本") or "")
                and str(source.get("建议编号") or "") == str(manifest.get("建议编号") or "")
                and str(source.get("建议版本") or "") == str(manifest.get("建议版本") or "")
                and str(source.get("规则编号") or "") == expected_rule
            )
            if not same:
                raise ValueError("收到来源与清单记录的生成来源不一致，不能替换")
        with store.edit(self.MODULE):
            target = find_by_id(store.rows(self.MODULE), manifest.get("id"))
            if target is not None:
                target["_received_sources"] = list(sources)
                manifest["_received_sources"] = list(sources)

    # ---------------------------------------------------------
    # 审批人核对
    # ---------------------------------------------------------
    def review(self, evidence_id: int) -> tuple[dict[str, Any] | None, str]:
        """审批人按清单核对建议里使用的风险版本；核对通过才标记已确认。"""
        manifest = store.find(self.MODULE, evidence_id)
        if manifest is None:
            return None, f"送审证据清单 {evidence_id} 不存在"
        if manifest.get("status") == "已确认":
            return manifest, "该送审证据清单已核对确认"
        if manifest.get("_evidence_kind") == QUALITY_UNVERIFIABLE:
            return manifest, "来源无法补证，只能回查旧结论，不能标记为已核验"
        if not manifest.get("_effective", True):
            return manifest, "审批存在版本冲突，清单暂不能确认"

        approval = store.find("approval", manifest.get("_approval_id"))
        problem = self._check_identity(manifest, approval)
        if problem:
            return manifest, problem

        with store.edit(self.MODULE):
            target = store.find(self.MODULE, evidence_id)
            if target is not None:
                target["status"] = "已确认"
                target["pending"] = False
                target["_reviewed_at"] = str((approval or {}).get("审批时间") or "")
                target["_reviewed_by"] = str((approval or {}).get("审批人") or "")

        if approval is not None:
            with store.edit("approval"):
                target = store.find("approval", approval["id"])
                if target is not None:
                    target["_reviewed"] = True
                    target["_reviewed_manifest"] = manifest.get("登记编号", "")
                    target["_manifest_code"] = manifest.get("登记编号", "")
                    target["_manifest_fingerprint"] = manifest.get("_source_fingerprint", "")

        return store.find(self.MODULE, evidence_id), "送审证据清单已核对"

    def _check_identity(
        self, manifest: dict[str, Any], approval: dict[str, Any] | None
    ) -> str:
        if approval is None:
            return "找不到对应审批，清单不能确认"
        if str(approval.get("登记编号") or "") != str(manifest.get("审批编号") or ""):
            return "清单的审批编号与审批记录不一致"
        if str(approval.get("_evidence_code") or "") and str(
            approval.get("_evidence_code")
        ) != str(manifest.get("登记编号") or ""):
            return "审批已绑定另一份送审证据清单"
        if str(approval.get("_replacement_code") or "") and str(
            approval.get("_replacement_code")
        ) != str(manifest.get("建议编号") or ""):
            return "清单的建议编号与审批记录不一致"

        replacement = find_by_id(
            store.rows("replacement"), manifest.get("_replacement_id")
        )
        if replacement is not None:
            if str(replacement.get("登记编号") or "") != str(
                manifest.get("建议编号") or ""
            ):
                return "清单的建议编号与原建议记录不一致"
            version = str(replacement.get("生效版本") or "")
            if version != str(manifest.get("建议版本") or ""):
                return "建议版本已变化，请重新核对送审证据"

        risk = find_by_id(store.rows("risk_entry"), manifest.get("_risk_id"))
        if risk is not None:
            if str(risk.get("生效版本") or "") != str(manifest.get("风险版本") or ""):
                return "清单的风险版本与风险记录不一致"
            if manifest.get("_evidence_kind") == QUALITY_RECEIVED:
                expected = source_fingerprint(
                    approval_code=str(manifest.get("审批编号") or ""),
                    replacement_code=str(manifest.get("建议编号") or ""),
                    replacement_version=str(manifest.get("建议版本") or ""),
                    risk_code=str(manifest.get("风险编号") or ""),
                    risk_version=str(manifest.get("风险版本") or ""),
                    scan_code=str(manifest.get("扫描编号") or ""),
                    received_sources=manifest.get("_received_sources") or [],
                )
                if expected != manifest.get("_source_fingerprint"):
                    return "清单来源指纹校验失败，不能确认"
        return ""

    # ---------------------------------------------------------
    # 从旧通知恢复
    # ---------------------------------------------------------
    def restore(
        self,
        approval_id: int,
        *,
        received_sources: Any = None,
        receipt_code: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        """恢复一份尚未结案的旧审批：只补一份签章申请，不覆盖另一版本确认。

        恢复只补清单回查和核对，不把未核验来源升级成已核验证据。
        """
        approval = store.find("approval", approval_id)
        if approval is None:
            return None, f"审批节点 {approval_id} 不存在"
        if approval.get("status") == "已撤回":
            return approval, "已撤回的审批不能恢复"
        if not approval.get("_effective", True) or approval.get("_record_state") in (
            "未生效", "来源不完整（未生效）",
        ):
            return approval, "该审批与其他版本存在冲突，需先合并责任范围再恢复"

        try:
            manifest = self.ensure_binding(
                approval, received_sources=received_sources
            )
        except ValueError as error:
            return approval, str(error)
        if manifest is None:
            return approval, "无法为审批生成送审证据清单"

        # 恢复只补清单核对，不把未核验来源升级成已核验证据。
        if manifest.get("status") != "已确认":
            reviewed, message = self.review(manifest["id"])
            if reviewed is None or reviewed.get("status") != "已确认":
                self._mark_restored(approval, manifest, None, receipt_code)
                return approval, (
                    f"已恢复审批 {approval.get('登记编号', '')}，"
                    f"但{message or '送审证据尚未核对'}"
                )
            if reviewed.get("_evidence_kind") == QUALITY_UNVERIFIABLE:
                self._mark_restored(approval, manifest, None, receipt_code)
                return approval, (
                    f"已恢复审批 {approval.get('登记编号', '')}，"
                    "来源无法补证，旧摘要只能回查，未生成签章申请"
                )
            if not manifest.get("_effective", True):
                self._mark_restored(approval, manifest, None, receipt_code)
                return approval, (
                    f"已恢复审批 {approval.get('登记编号', '')}，"
                    "清单存在版本冲突，未生成签章申请"
                )
            manifest = reviewed

        # 同一旧回执只允许一次签章申请：已有记录就返回原记录。
        existing = self._existing_stamp(approval)
        if existing is not None:
            self._mark_restored(approval, manifest, existing, receipt_code)
            return approval, (
                f"该审批已有签章申请 {existing.get('登记编号', '')}，未重复生成"
            )

        stamp = self._create_stamp_from_manifest(
            approval,
            manifest,
            restored_from=receipt_code or str(manifest.get("登记编号") or ""),
        )
        self._mark_restored(approval, manifest, stamp, receipt_code)
        if stamp is None:
            return approval, "送审证据清单未确认，未生成签章申请"
        if stamp.get("_adopted_legacy_stamp"):
            return approval, (
                f"旧回执 {stamp.get('登记编号', '')} 按批准版本承接，未新增签章申请"
            )
        return approval, f"已按送审证据清单恢复签章申请 {stamp.get('登记编号', '')}"

    # ---------------------------------------------------------
    # 给审批 / 签章使用的公共入口
    # ---------------------------------------------------------
    def manifest_for_approval(self, approval_id: Any) -> dict[str, Any] | None:
        if approval_id in (None, ""):
            return None
        rows = store.rows(self.MODULE)
        return next(
            (row for row in rows
             if row.get("_approval_id") == approval_id
             or (row.get("_approval_id") is None
                 and row.get("_approval_code")
                 and row.get("_approval_code") == _approval_code_of(approval_id))),
            None,
        )

    def manifest_for_code(self, code: str) -> dict[str, Any] | None:
        if not code:
            return None
        return next(
            (row for row in store.rows(self.MODULE) if row.get("登记编号") == code),
            None,
        )

    def create_stamp_for_approval(
        self, approval: dict[str, Any], manifest: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        """审批通过后由签章管理承接同一批准范围（幂等）。"""
        existing = self._existing_stamp(approval)
        if existing is not None:
            return existing, f"该审批已有签章申请 {existing.get('登记编号', '')}，未重复生成"
        stamp = self._create_stamp_from_manifest(
            approval, manifest, restored_from=""
        )
        if stamp is None:
            return None, "送审证据清单未确认，签章管理暂不受理"
        return stamp, f"已生成签章申请 {stamp.get('登记编号', '')}"

    def _create_stamp_from_manifest(
        self,
        approval: dict[str, Any],
        manifest: dict[str, Any],
        *,
        restored_from: str,
    ) -> dict[str, Any] | None:
        if manifest.get("status") != "已确认":
            return None
        if manifest.get("_evidence_kind") == QUALITY_UNVERIFIABLE:
            return None
        if not manifest.get("_effective", True):
            return None
        replacement_code = str(manifest.get("建议编号") or "")
        risk_version = str(manifest.get("风险版本") or "")
        adopted_stamp_id: int | None = None
        with store.edit("stamp"):
            rows = store.rows("stamp")
            # 同一审批已经有一份有效申请时，不再开第二份。
            approval_code = str(approval.get("登记编号") or "")
            claimable = [
                row for row in rows
                if (row.get("_approval_id") == approval.get("id")
                    or (approval_code and str(row.get("审批单号") or "") == approval_code))
                and row.get("_source_protocol") == "legacy"
                and row.get("_link_state") != "重复签章申请（未生效）"
                and str(row.get("生效版本") or "") == str(manifest.get("建议版本") or "")
                and not row.get("_adopted_legacy_stamp")
            ]
            if claimable:
                # 旧回执本来就是这次批准范围的那一份：原记录标记承接，
                # 版本或来源对不上的旧凭据仍然保持“未关联”。
                legacy = claimable[0]
                legacy.update({
                    "_source_protocol": PROTOCOL,
                    "_manifest_code": manifest.get("登记编号", ""),
                    "_source_fingerprint": manifest.get("_source_fingerprint", ""),
                    "_link_state": "旧回执按批准版本承接",
                    "_stamp_state": "由旧回执恢复",
                    "_restored_from": restored_from,
                    "_replacement_code": replacement_code,
                    "_risk_version": risk_version,
                })
                return legacy
            if any(
                (row.get("_approval_id") == approval.get("id")
                 or (approval_code and str(row.get("审批单号") or "") == approval_code))
                and row.get("_stamp_state") not in (
                    "重复签章申请（未生效）", "待恢复签章", "已撤回",
                )
                and row.get("_link_state") != "重复签章申请（未生效）"
                for row in rows
            ):
                return None
            stamp_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
            note_lines = [
                "审批通过后自动生成签章申请",
                f"关联审批：{approval.get('登记编号', '')}",
                f"送审证据清单：{manifest.get('登记编号', '')}",
                f"原修正建议：{replacement_code}",
                f"风险版本：{risk_version or '—'}",
            ]
            if restored_from:
                note_lines.append(f"由旧回执恢复：{restored_from}")
            record = {
                "id": stamp_id,
                "签章类型": "合同专用章",
                "用章时间": str(approval.get("审批时间") or ""),
                "用章人员": str(approval.get("审批人") or ""),
                "审批单号": str(approval.get("登记编号") or ""),
                "登记编号": f"STAM-{stamp_id:04d}",
                "负责人": str(approval.get("审批人") or ""),
                "生效版本": str(manifest.get("建议版本") or ""),
                "备注说明": "\n".join(note_lines),
                "status": "草稿",
                "pending": True,
                "abnormal": False,
                "_adopted_legacy_stamp": adopted_stamp_id,
                "_approval_id": approval.get("id"),
                "_approval_code": approval.get("登记编号", ""),
                "_manifest_code": manifest.get("登记编号", ""),
                "_source_fingerprint": manifest.get("_source_fingerprint", ""),
                "_replacement_code": replacement_code,
                "_risk_version": risk_version,
                "_stamp_state": "由审批通过承接" if not restored_from else "由旧回执恢复",
                "_restored_from": restored_from,
            }
            rows.append(record)
            return record

    def _existing_stamp(self, approval: dict[str, Any]) -> dict[str, Any] | None:
        """同一旧回执只认一份签章申请。

        迁移时被标为重复/未生效的旧记录不算申请；未迁移的旧记录如果版本
        与本次批准范围一致，才算“已经交给签章的那一份”。
        """
        rows = store.rows("stamp")
        approval_id = approval.get("id")
        code = str(approval.get("登记编号") or "")
        found = [
            row for row in rows
            if row.get("_approval_id") == approval_id
            or (code and str(row.get("审批单号") or "") == code)
        ]
        valid = [
            row for row in found
            if row.get("_stamp_state") not in (
                "重复签章申请（未生效）", "待恢复签章", "已撤回",
                "审批未生效，旧凭据未关联",
                "旧凭据未关联",
                "旧凭据版本与清单不一致，未关联新版本",
            )
            and row.get("_link_state") not in (
                "重复签章申请（未生效）",
                "审批未生效，旧凭据未关联",
                "旧凭据未关联",
                "旧凭据版本与清单不一致，未关联新版本",
            )
        ]
        if not valid:
            return None
        canonical = [
            row for row in valid
            if row.get("_source_protocol") == PROTOCOL
            and str(row.get("_manifest_code") or "")
        ]
        if canonical:
            # 先按本审批绑定的清单找；没有清单时才按生效版本区分版本。
            wanted = str(approval.get("_evidence_code") or "")
            if wanted:
                by_manifest = [
                    row for row in canonical
                    if str(row.get("_manifest_code") or "") == wanted
                ]
                if by_manifest:
                    return min(by_manifest, key=lambda row: int(row.get("id", 0)))
                return None
            version = str(approval.get("_replacement_version") or approval.get("生效版本") or "")
            by_version = [
                row for row in canonical
                if not version or str(row.get("生效版本") or "") == version
            ]
            if by_version:
                return min(by_version, key=lambda row: int(row.get("id", 0)))
            return None
        legacy = [row for row in valid if row.get("_source_protocol") == "legacy"]
        if legacy:
            version = str(
                approval.get("_replacement_version")
                or approval.get("生效版本")
                or ""
            )
            matching = [
                row for row in legacy
                if not version or str(row.get("生效版本") or "") == version
            ]
            return matching[0] if matching else None
        return min(valid, key=lambda row: int(row.get("id", 0)))

    def _mark_restored(
        self,
        approval: dict[str, Any],
        manifest: dict[str, Any],
        stamp: dict[str, Any] | None,
        receipt_code: str,
    ) -> None:
        with store.edit("approval"):
            target = store.find("approval", approval.get("id"))
            if target is None:
                return
            target.setdefault("_evidence_code", manifest.get("登记编号", ""))
            target.setdefault("送审证据清单", manifest.get("登记编号", ""))
            target.setdefault("来源核验", manifest.get("核验状态", ""))
            if target.get("_restored"):
                return
            target["_restored"] = True
            target["_restored_manifest"] = manifest.get("登记编号", "")
            target["_restored_stamp"] = (stamp or {}).get("登记编号", "")
            target["_restored_from"] = receipt_code
            if stamp is not None:
                # 恢复后审批记录要能直接对到同一份签章申请，避免二次生成。
                target["_stamp_code"] = stamp.get("登记编号", "")
                target["_manifest_code"] = manifest.get("登记编号", "")
            # 只补恢复标记，不覆盖另一版本已经写下的审批结论。
            target.setdefault("流转状态", "待审批")
            if stamp is None or stamp.get("_stamp_state") in (
                "审批未生效，旧凭据未关联",
                "旧凭据版本与清单不一致，未关联新版本",
                "旧凭据未关联",
            ):
                # 旧凭据还没确认归属，不能记成“已恢复签章申请”。
                target["_stamp_state"] = "待恢复签章"
                return
            target["_stamp_state"] = "已恢复签章申请"

    # ---------------------------------------------------------
    # 其他读取
    # ---------------------------------------------------------
    def list_for_approval_code(self, code: str) -> list[dict[str, Any]]:
        return [
            row for row in store.rows(self.MODULE)
            if row.get("审批编号") == code
        ]

    def review_trail(self, code: str) -> dict[str, Any]:
        """重新打开签章申请页面时，对照旧审批、原建议与实际交给签章的来源。"""
        manifests = [
            row for row in store.rows(self.MODULE)
            if row.get("审批编号") == code
        ]
        stamps = [
            row for row in store.rows("stamp")
            if str(row.get("审批单号") or "") == code
        ]
        return {
            "审批编号": code,
            "送审证据清单": manifests,
            "签章申请": stamps,
            "签章数量": len(stamps),
            "重复签章": len(stamps) > 1,
        }

    def _next_id(self, rows: list[dict[str, Any]]) -> int:
        return max((int(row.get("id", 0)) for row in rows), default=0) + 1

    @staticmethod
    def _code(entry_id: int) -> str:
        return f"EVID-{entry_id:04d}"


def _approval_code_of(approval_id: Any) -> str:
    """清单里可能只存了审批编号；按 id 回查审批编号用于兼容旧清单。"""
    approval = find_by_id(store.rows("approval"), approval_id)
    return str((approval or {}).get("登记编号") or "")


# 供审批服务在通过时直接调用
def evidence_service() -> EvidenceService:
    from app.services import service_for

    service = service_for("evidence")
    assert isinstance(service, EvidenceService)
    return service
