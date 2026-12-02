"""部署迁移：把存量数据库里的建议来源、审批关系、签章回执核清。

启动时执行一次，可重复执行。全部判断只依赖库里的旧编号和记录主键：
* 不为历史建议补写“新扫描出的”来源；
* 同一条原建议（含复核重做版本）只保留一份有效审批；两个版本来源不同时
  两份都暂缓生效，等人工把责任范围合并后再放行；
* 旧签章回执只关联与其审批版本一致的清单，绝不挂到新版本；
* 同一旧回执已经存在签章申请时只做标记，不新增申请。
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
    first_code,
    resolve_risk,
    resolve_scan,
    version_rank,
)
from app.store import store as default_store


EVIDENCE_MODULE = "evidence"
CONFLICT_NOTE = "同一条原建议存在另一版本审批，责任范围未合并"


def bootstrap(store=default_store) -> dict[str, Any]:
    """执行送审来源协议迁移，返回一份可核对的迁移回执。"""
    replacements = store.rows("replacement")
    risks = store.rows("risk_entry")
    scanners = store.rows("clause_scanner")
    approvals = store.rows("approval")
    stamps = store.rows("stamp")
    evidence = store.rows(EVIDENCE_MODULE)

    manifests: list[dict[str, Any]] = []
    next_id = max((int(row.get("id", 0)) for row in evidence), default=0) + 1
    manifest_by_approval: dict[int, dict[str, Any]] = {}

    # 已有清单先按审批回填索引；清单一经生成就不再重算。
    for row in evidence:
        approval_id = row.get("_approval_id")
        if approval_id not in (None, "") and int(approval_id) not in manifest_by_approval:
            manifest_by_approval[int(approval_id)] = row

    for approval in approvals:
        if int(approval.get("id", -1)) in manifest_by_approval:
            continue
        lineage, replacement, replacement_code = approval_lineage(approval, replacements)
        risk, risk_code, _ = resolve_risk(replacement, risks)
        scan, scan_code, _ = resolve_scan(risk, scanners)

        if not (replacement and risk):
            quality = QUALITY_UNVERIFIABLE
        elif _has_direct_chain(approval, replacement, risks, scanners):
            # 建议直接引用了风险记录，风险记录又直接引用了扫描报告：
            # 这一组来源在生成时就已随建议交付，可以按“已接收”处理。
            quality = QUALITY_RECEIVED
        elif approval.get("_received_sources") and str(
            approval.get("_received_quality") or ""
        ) != QUALITY_BACKFILLED:
            quality = QUALITY_RECEIVED
        else:
            # 只有旧编号可回查：只能补成历史回查，不能算已核验。
            quality = QUALITY_BACKFILLED

        manifest = build_manifest(
            approval,
            replacement,
            risk,
            scan,
            evidence_id=next_id,
            evidence_code=f"EVID-{next_id:04d}",
            quality=quality,
            replacement_code=replacement_code,
            risk_code=risk_code,
            scan_code=scan_code,
            received_sources=list(approval.get("_received_sources") or [])
            if quality == QUALITY_RECEIVED else [],
        )
        manifest["_lineage"] = lineage
        next_id += 1
        manifests.append(manifest)
        manifest_by_approval[int(approval["id"])] = manifest

    # ---- 审批关系：同一来源脉络只认一份有效审批 ----
    approval_patches = _approval_relations(
        approvals, replacements, manifest_by_approval
    )

    # ---- 审批与清单的绑定标记 ----
    for approval in approvals:
        manifest = _manifest_for(approval, manifest_by_approval)
        patch = approval_patches.setdefault(int(approval["id"]), {})
        _, replacement, replacement_code = approval_lineage(approval, replacements)
        if replacement_code and not approval.get("_replacement_code"):
            patch.setdefault("_replacement_code", replacement_code)
        if replacement is not None:
            if not approval.get("_replacement_id"):
                patch.setdefault("_replacement_id", replacement.get("id"))
            if not approval.get("_replacement_version"):
                patch.setdefault(
                    "_replacement_version", replacement.get("生效版本", "")
                )
            if not approval.get("_lineage"):
                patch.setdefault("_lineage", (manifest or {}).get("_lineage", ""))
        if manifest is None:
            continue
        state = patch.get("_record_state")
        if state and state != "有效":
            patch["送审证据清单"] = ""
        patch.update({
            "_source_protocol": PROTOCOL,
            "_evidence_code": manifest.get("登记编号", ""),
            "_evidence_fingerprint": manifest.get("_source_fingerprint", ""),
            "_evidence_quality": manifest.get("_evidence_kind", ""),
            "_effective": patch.get("_effective", True),
        })
        patch.setdefault("_record_state", "有效")
        if patch["_effective"]:
            # 审批记录上直接能看到核对入口的编号，列表页不用再查清单表。
            patch.setdefault("送审证据清单", manifest.get("登记编号", ""))
            patch.setdefault("来源核验", manifest.get("核验状态", ""))

    approvals = _preview(approvals, approval_patches)
    manifest_patches = _manifests_with_conflicts(
        approvals, manifest_by_approval, approval_patches
    )

    # ---- 签章回执：只关联版本一致的清单，重复申请不再新增 ----
    stamp_patches = _audit_stamps(
        stamps, approvals, manifest_by_approval, approval_patches
    )

    # ---- 落库 ----
    if manifests:
        with store.edit(EVIDENCE_MODULE):
            rows = store.rows(EVIDENCE_MODULE)
            known_ids = {int(row.get("id", 0)) for row in rows}
            for manifest in manifests:
                if int(manifest["id"]) not in known_ids:
                    manifest.setdefault("生效", "是")
                    manifest.setdefault("替代审批编号", "")
                    manifest.setdefault("_effective", True)
                    rows.append(manifest)
                    known_ids.add(int(manifest["id"]))
    if manifest_patches:
        with store.edit(EVIDENCE_MODULE):
            rows = store.rows(EVIDENCE_MODULE)
            by_id = {int(row.get("id", -1)): row for row in rows}
            for entry_id, patch in manifest_patches.items():
                target = by_id.get(entry_id)
                if target is not None and _changed(target, patch):
                    target.update(patch)

    if approval_patches:
        with store.edit("approval"):
            rows = store.rows("approval")
            for entry_id, patch in approval_patches.items():
                target = find_by_id(rows, entry_id)
                if target is not None and _changed(target, patch):
                    target.update(patch)

    if stamp_patches:
        with store.edit("stamp"):
            rows = store.rows("stamp")
            for entry_id, patch in stamp_patches.items():
                target = find_by_id(rows, entry_id)
                if target is not None and _changed(target, patch):
                    target.update(patch)

    return {
        "protocol": PROTOCOL,
        "manifests_created": len(manifests),
        "approvals_marked_conflict": sum(
            1 for patch in approval_patches.values() if not patch.get("_effective", True)
        ),
        "legacy_stamps_unlinked": sum(
            1 for patch in stamp_patches.values()
            if patch.get("_source_protocol") == "legacy"
        ),
        "stamps_marked_duplicate": sum(
            1 for patch in stamp_patches.values()
            if patch.get("_link_state") == "重复签章申请（未生效）"
        ),
        "approvals_total": len(approvals),
        "manifests_total": len(store.rows(EVIDENCE_MODULE)),
    }


def _approval_relations(
    approvals: list[dict[str, Any]],
    replacements: list[dict[str, Any]],
    manifest_by_approval: dict[int, dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    """同一来源脉络只认一份有效审批。"""
    active = [row for row in approvals if row.get("status") != "已撤回"]
    groups: dict[str, list[dict[str, Any]]] = {}
    for approval in active:
        lineage, _, code = approval_lineage(approval, replacements)
        groups.setdefault(lineage or code or f"approval:{approval.get('id')}", []).append(
            approval
        )

    patches: dict[int, dict[str, Any]] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        complete = [
            row for row in members if _manifest_for(row, manifest_by_approval) is not None
        ]

        primary = (
            min(
                complete,
                key=lambda row: (
                    _negated_rank(_approval_version(row, replacements)),
                    int(row.get("id", 0)),
                ),
            )
            if complete
            else None
        )
        primary_code = str((primary or {}).get("登记编号") or "")
        # 这里的“另一版本”指复核重做出来的版本；同一建议的两个审批就算
        # 来源指纹不同（比如下半份来源只补一半），也不构成两个责任版本。
        conflicting = (
            _distinct_versions(complete, replacements, primary) if primary else False
        )

        for approval in members:
            manifest = _manifest_for(approval, manifest_by_approval)
            if manifest is None:
                if primary is not None:
                    patches[int(approval["id"])] = {
                        "_effective": False,
                        "_record_state": "来源不完整（未生效）",
                        "_conflict_with": primary_code,
                        "_conflict_reason": "该版本没有完整的送审来源，仅可由另一份有效审批代表",
                        "流转状态": "来源不完整（未生效）",
                    }
                continue
            if conflicting:
                # 两个版本各自绑定自己的生成来源，流程可以分别走完；
                # 但互相标记责任范围冲突，绝不能拿一份的结论去覆盖另一份。
                patches[int(approval["id"])] = {
                    "_effective": True,
                    "_record_state": "责任范围冲突（待核对）",
                    "_conflict_with": "、".join(
                        str(row.get("登记编号") or "")
                        for row in complete
                        if row is not approval
                    ),
                    "_conflict_reason": CONFLICT_NOTE,
                    "流转状态": "责任范围冲突（待核对）",
                }
                continue
            if approval is primary:
                continue
            # 同一版本被登记了两次：只保留一份有效审批。
            patches[int(approval["id"])] = {
                "_effective": False,
                "_record_state": "未生效",
                "_conflict_with": primary_code,
                "_conflict_reason": "同一条原建议存在重复审批，仅保留一份有效",
                "流转状态": "重复审批（未生效）",
            }
    return patches


def _has_direct_chain(
    approval: dict[str, Any],
    replacement: dict[str, Any] | None,
    risks: list[dict[str, Any]],
    scanners: list[dict[str, Any]],
) -> bool:
    """建议→风险→扫描是否都是直接引用的同一条生成链。"""
    if replacement is None:
        return False
    same_replacement = (
        replacement.get("id") == approval.get("_replacement_id")
        or approval.get("_replacement_code") == replacement.get("登记编号")
    )
    if not same_replacement:
        return False
    risk = find_by_id(risks, replacement.get("_risk_id"))
    if risk is None:
        return False
    if risk.get("_scan_id"):
        return find_by_id(scanners, risk["_scan_id"]) is not None
    # 扫描编号与风险记录由同一次扫描一起写入时，主键相同。
    direct_scan = replacement.get("_scan_id")
    return bool(direct_scan) and find_by_id(scanners, direct_scan) is not None


def _preview(
    approvals: list[dict[str, Any]], patches: dict[int, dict[str, Any]]
) -> list[dict[str, Any]]:
    """在内存里套用审批补丁，供后续步骤读到未落库的引用信息。"""
    preview: list[dict[str, Any]] = []
    for approval in approvals:
        copy = dict(approval)
        copy.update(patches.get(int(copy.get("id", -1)), {}))
        preview.append(copy)
    return preview


def _distinct_versions(
    members: list[dict[str, Any]],
    replacements: list[dict[str, Any]],
    primary: dict[str, Any] | None,
) -> bool:
    """同一来源脉络里是否出现了另一个建议版本（复核重做）。"""
    if primary is None:
        return False
    primary_scope = _scope(primary, replacements)
    return any(
        _scope(row, replacements) != primary_scope
        for row in members
        if row is not primary
    )


def _scope(
    approval: dict[str, Any], replacements: list[dict[str, Any]]
) -> str:
    """审批覆盖的责任范围：建议主键（或编号）+ 版本。"""
    _, replacement, code = approval_lineage(approval, replacements)
    version = _approval_version(approval, replacements)
    identity = (
        str(replacement.get("id")) if replacement is not None else str(code or "")
    )
    return f"{identity}@{version}"


def _manifests_with_conflicts(
    approvals: list[dict[str, Any]],
    manifest_by_approval: dict[int, dict[str, Any]],
    approval_patches: dict[int, dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    """把审批冲突结论补到清单上；已有清单只补字段，不改来源与指纹。"""
    patches: dict[int, dict[str, Any]] = {}
    for approval in approvals:
        manifest = _manifest_for(approval, manifest_by_approval)
        if manifest is None:
            continue
        patch = approval_patches.get(int(approval["id"]), {})
        if patch.get("_effective") is False:
            patches[int(manifest["id"])] = {
                "生效": "否",
                "_effective": False,
                "替代审批编号": patch.get("_conflict_with", ""),
                "_conflict_with": patch.get("_conflict_with", ""),
                "_conflict_reason": patch.get("_conflict_reason", ""),
            }
    return patches


def _approval_version(
    approval: dict[str, Any], replacements: list[dict[str, Any]]
) -> str:
    version = str(approval.get("_replacement_version") or "")
    if version:
        return version
    _, replacement, _ = approval_lineage(approval, replacements)
    return str((replacement or {}).get("生效版本") or approval.get("生效版本") or "")


def _negated_rank(version: str) -> tuple[int, str]:
    rank, text = version_rank(version)
    return (-rank, text)


def _manifest_for(
    approval: dict[str, Any], manifest_by_approval: dict[int, dict[str, Any]]
) -> dict[str, Any] | None:
    return manifest_by_approval.get(int(approval.get("id", -1)))


def _changed(entry: dict[str, Any], patch: dict[str, Any]) -> bool:
    return any(entry.get(key) != value for key, value in patch.items())


def _audit_stamps(
    stamps: list[dict[str, Any]],
    approvals: list[dict[str, Any]],
    manifest_by_approval: dict[int, dict[str, Any]],
    approval_patches: dict[int, dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    """给旧回执定性：能对上版本和来源才关联清单，否则只保留旧凭据。"""
    by_approval_id = {int(a.get("id", -1)): a for a in approvals}
    by_approval_code = {str(a.get("登记编号", "")): a for a in approvals}
    patches: dict[int, dict[str, Any]] = {}
    linked: dict[str, int] = {}

    for stamp in stamps:
        stamp_id = int(stamp.get("id", -1))
        approval = None
        approval_id = stamp.get("_approval_id")
        if approval_id not in (None, ""):
            approval = by_approval_id.get(int(approval_id))
        code = str(stamp.get("审批单号") or "") or first_code(
            stamp.get("备注说明"), "approval"
        )
        if approval is None:
            approval = by_approval_code.get(code)

        manifest = (
            _manifest_for(approval, manifest_by_approval) if approval is not None else None
        )
        effective = (
            approval is not None
            and approval_patches.get(int(approval["id"]), {}).get("_effective", True)
        )
        replacement_code = str(
            (approval or {}).get("_replacement_code")
            or first_code(stamp.get("备注说明"), "replacement")
        )
        stamp_version = str(stamp.get("生效版本") or "")

        patch = _stamp_patch(manifest, effective, replacement_code, stamp_version)
        if patch.get("_manifest_code"):
            first_id = linked.get(patch["_manifest_code"])
            if first_id is not None:
                patch = {
                    "_manifest_code": "",
                    "_link_state": "重复签章申请（未生效）",
                    "_stamp_state": "重复签章申请（未生效）",
                    "_duplicate_of_stamp": str(
                        next(
                            (
                                row.get("登记编号", "")
                                for row in stamps
                                if int(row.get("id", -1)) == first_id
                            ),
                            "",
                        )
                    ),
                    "_source_protocol": PROTOCOL,
                    "_source_fingerprint": "",
                }
            else:
                linked[patch["_manifest_code"]] = stamp_id
        patches[stamp_id] = patch
    return patches


def _stamp_patch(
    manifest: dict[str, Any] | None,
    approval_effective: bool,
    replacement_code: str,
    stamp_version: str,
) -> dict[str, Any]:
    """旧回执的定性结果。

    ``_stamp_state`` 是签章页自己展示的状态，``_link_state`` 是迁移备注；
    两者都保持“未生效”时，恢复逻辑才不会把旧回执误当成已交付的申请。
    """
    if manifest is None:
        return {
            "_source_protocol": "legacy",
            "_manifest_code": "",
            "_source_fingerprint": "",
            "_link_state": "旧凭据未关联",
            "_stamp_state": "旧凭据未关联",
        }
    if not approval_effective or not manifest.get("_effective", False):
        return {
            "_source_protocol": "legacy",
            "_manifest_code": "",
            "_source_fingerprint": "",
            "_link_state": "审批未生效，旧凭据未关联",
            "_stamp_state": "审批未生效，旧凭据未关联",
        }
    version_ok = bool(stamp_version) and stamp_version == str(
        manifest.get("建议版本") or ""
    )
    hint_ok = (
        not replacement_code
        or not manifest.get("建议编号")
        or replacement_code == str(manifest.get("建议编号"))
    )
    if version_ok and hint_ok:
        return {
            "_source_protocol": PROTOCOL,
            "_manifest_code": manifest.get("登记编号", ""),
            "_source_fingerprint": manifest.get("_source_fingerprint", ""),
            "_link_state": "按审批版本关联",
            "_stamp_state": "按审批版本关联",
        }
    return {
        "_source_protocol": "legacy",
        "_manifest_code": "",
        "_source_fingerprint": "",
        "_link_state": "旧凭据版本与清单不一致，未关联新版本",
        "_stamp_state": "旧凭据版本与清单不一致，未关联新版本",
    }
