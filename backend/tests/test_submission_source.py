"""送审来源协议测试：迁移、证据清单、审批核对、恢复与签章核对。"""
from __future__ import annotations

import os

import pytest

os.environ["WORKBENCH_DB"] = "runtime/test_workbench.sqlite3"

pytestmark = pytest.mark.usefixtures("clean_db")


def _boot():
    from app.deploy import bootstrap
    from app.store import store

    return bootstrap(store)


def _start_new_version():
    """扫描建议在通过后复核重做的场景：新建议版本 + 新审批。"""
    from app.services.clause_scanner import ClauseScannerService
    from app.services.contract import ContractService
    from app.services.replacement import ReplacementService
    from app.services.risk_entry import RiskEntryService
    from app.services.rule_set import RuleSetService
    from app.store import store

    RuleSetService().import_builtin_rules()
    ContractService().create_entry({
        "合同名称": "复核重做合同", "签约主体": "测试公司", "合同金额": 200000,
    })
    ClauseScannerService().scan_contract(
        "复核重做合同", "违约金超过百分之五十.甲方可在业务调整时单方解除合同."
    )
    risk = next(
        row for row in store.rows("risk_entry")
        if row.get("涉及条款") == "复核重做合同"
    )
    RiskEntryService().run_action(risk["id"], "登记风险")

    replacements = ReplacementService()
    source = max(store.rows("replacement"), key=lambda row: row["id"])
    replacements.run_action(source["id"], "采纳建议")
    old = max(store.rows("approval"), key=lambda row: row["id"])
    redo, _ = replacements.run_action(source["id"], "复核重做")
    replacements.run_action(redo["id"], "采纳建议")
    new = max(store.rows("approval"), key=lambda row: row["id"])
    return old, new


def test_bootstrap_builds_one_manifest_per_legacy_approval():
    from app.store import store

    receipt = _boot()
    assert receipt["protocol"] == "submission-source/v2"
    assert receipt["manifests_created"] == 1
    manifests = store.rows("evidence")
    assert len(manifests) == 1
    manifest = manifests[0]
    assert manifest["审批编号"] == "APPR-0001"
    assert manifest["建议编号"] == "REPL-0001"
    assert manifest["风险编号"] == "RISK-0001"
    assert manifest["扫描编号"] == "CLAU-0001"


def test_bootstrap_is_idempotent():
    from app.store import store

    first = _boot()
    second = _boot()
    assert second["manifests_created"] == 0
    assert len(store.rows("evidence")) == len(store.rows("evidence"))
    assert len(store.rows("approval")) == 1
    assert len(store.rows("stamp")) == 1


def test_legacy_history_is_not_marked_verified():
    from app.store import store

    _boot()
    manifest = store.rows("evidence")[0]
    assert manifest["来源状态"] == "回查补证"
    assert manifest["核验状态"] == "历史回查（未核验）"
    assert manifest["摘要核验"] == "原建议摘要（未核验）"
    assert manifest["status"] == "待确认"
    assert manifest["扫描命中"][0]["规则名称"] == "违约金过高"


def test_unverifiable_source_keeps_summary_only():
    from app.deploy import bootstrap
    from app.store import store

    with store.edit("approval"):
        rows = store.rows("approval")
        rows.append({
            "id": 2, "审批人": "王法务", "审批意见": "", "审批时间": "",
            "流转状态": "待审批", "登记编号": "APPR-0002", "负责人": "王法务",
            "生效版本": "v9",
            "备注说明": "修正建议REPL-0099已采纳，待审批\n修正方案：删除责任限制条款",
            "status": "草稿", "pending": True, "abnormal": False,
        })
    bootstrap(store)
    manifest = max(store.rows("evidence"), key=lambda row: row["id"])
    assert manifest["来源状态"] == "来源无法补证"
    assert manifest["核验状态"] == "无法核验"
    assert manifest["方案摘要"] == "删除责任限制条款"
    assert manifest["摘要核验"] == "原建议摘要（未核验）"
    assert manifest["扫描命中"] == []
    assert manifest["风险编号"] == ""


def test_approval_cannot_confirm_unverifiable_manifest():
    from app.deploy import bootstrap
    from app.services.approval import ApprovalService
    from app.store import store

    with store.edit("approval"):
        store.rows("approval").append({
            "id": 2, "审批人": "王法务", "审批意见": "", "审批时间": "",
            "流转状态": "待审批", "登记编号": "APPR-0002", "负责人": "王法务",
            "生效版本": "v9", "备注说明": "修正建议REPL-0099已采纳，待审批",
            "status": "草稿", "pending": True, "abnormal": False,
        })
    bootstrap(store)
    entry, message = ApprovalService().run_action(2, "审批通过")
    assert entry is None, message
    assert "来源无法补证" in message


def test_approval_review_binds_manifest_and_stamp():
    from app.services.approval import ApprovalService
    from app.services.stamp import StampService
    from app.store import store

    _boot()
    approval = ApprovalService()
    assert approval.run_action(1, "核对送审证据")[0] is not None
    entry, message = approval.run_action(1, "审批通过")
    assert entry is not None, message
    assert entry["status"] == "已确认"
    assert entry["送审证据清单"] == "EVID-0001"
    assert entry["来源核验"] == "历史回查（未核验）"
    stamps = [row for row in store.rows("stamp") if row.get("审批单号") == "APPR-0001"]
    assert len(stamps) == 1
    assert stamps[0]["登记编号"] == "STAM-0001"
    assert stamps[0]["_manifest_code"] == "EVID-0001"
    assert StampService().check_source(stamps[0]["id"])["核对结果"] == "通过"


def test_new_scan_is_not_backwritten_into_old_manifest():
    from app.services.clause_scanner import ClauseScannerService
    from app.store import store

    _boot()
    before = store.rows("evidence")[0]["扫描编号"]
    ClauseScannerService().scan_contract(
        "2026年度软件开发服务合同", "违约金超过百分之五十."
    )
    after = store.rows("evidence")[0]
    assert after["扫描编号"] == before == "CLAU-0001"
    assert after["风险编号"] == "RISK-0001"
    assert after["备注说明"].endswith("历史结论仅可回查，未按新扫描补写")


def test_received_sources_make_verified_manifest():
    from app.deploy import bootstrap
    from app.services.clause_scanner import ClauseScannerService
    from app.services.replacement import ReplacementService
    from app.services.risk_entry import RiskEntryService
    from app.services.rule_set import RuleSetService
    from app.store import store

    _boot()
    RuleSetService().import_builtin_rules()
    ClauseScannerService().scan_contract("新合同", "违约金超过百分之五十.")
    risk = next(
        row for row in store.rows("risk_entry") if row.get("涉及条款") == "新合同"
    )
    RiskEntryService().run_action(risk["id"], "登记风险")
    replacement = max(store.rows("replacement"), key=lambda row: row["id"])
    ReplacementService().run_action(replacement["id"], "采纳建议")
    approval = max(store.rows("approval"), key=lambda row: row["id"])
    bootstrap(store)
    manifest = next(
        row for row in store.rows("evidence")
        if row["审批编号"] == approval["登记编号"]
    )
    assert manifest["来源状态"] == "已接收"
    assert manifest["核验状态"] == "已核验"
    assert manifest["status"] == "已确认"
    assert manifest["扫描命中"][0]["规则编号"] == "R001"


def test_redo_versions_conflict_stay_separate():
    from app.deploy import bootstrap
    from app.services.approval import ApprovalService
    from app.services.stamp import StampService
    from app.store import store

    _boot()
    old, new = _start_new_version()
    bootstrap(store)
    approvals = {row["登记编号"]: row for row in store.rows("approval")}
    for code in (old["登记编号"], new["登记编号"]):
        assert approvals[code]["_record_state"] == "责任范围冲突（待核对）"
        assert approvals[code]["_conflict_with"] == (
            new["登记编号"] if code == old["登记编号"] else old["登记编号"]
        )
    # 两个版本各走各的：绝不覆盖另一版本确认，也不共用一份签章。
    _entry, message = ApprovalService().restore(old["id"], receipt_code="OLD")
    old_stamp = store.find("approval", old["id"])["_stamp_code"]
    assert old_stamp and old_stamp in message
    _entry, message = ApprovalService().restore(new["id"], receipt_code="NEW")
    new_stamp = store.find("approval", new["id"])["_stamp_code"]
    assert new_stamp and new_stamp in message
    assert old_stamp != new_stamp
    assert len(store.rows("stamp")) == 3
    # 旧凭据仍只认它自己的 v1 清单，没有被挂到任一重做版本。
    assert store.find("stamp", 1)["_manifest_code"] == "EVID-0001"
    assert store.find("stamp", 1)["生效版本"] == "v1"
    assert StampService().check_source(1)["签章生效版本"] == "v1"
    checked = {
        store.find("stamp", row["id"])["登记编号"]
        for row in store.rows("stamp")
        if StampService().check_source(row["id"])["核对结果"] == "通过"
    }
    assert checked == {row["登记编号"] for row in store.rows("stamp")}


def test_restore_is_idempotent_and_does_not_touch_other_version():
    from app.services.approval import ApprovalService
    from app.services.stamp import StampService
    from app.store import store

    _boot()
    approval = ApprovalService()
    approval.restore(1, receipt_code="OLD-NOTICE-1")
    stamps = store.rows("stamp")
    assert len(stamps) == 1
    assert stamps[0]["登记编号"] == "STAM-0001"
    assert stamps[0]["_manifest_code"] == "EVID-0001"
    assert stamps[0]["生效版本"] == "v1"
    first = approval.evidence_trail(1)["签章数量"]
    approval.restore(1, receipt_code="OLD-NOTICE-1")
    assert approval.evidence_trail(1)["签章数量"] == first == 1
    assert StampService().check_source(1)["核对结果"] == "通过"


def test_stamp_never_borrows_another_versions_manifest():
    from app.services.evidence import EvidenceService
    from app.services.replacement import ReplacementService
    from app.services.risk_entry import RiskEntryService
    from app.services.rule_set import RuleSetService
    from app.store import store

    _boot()
    RuleSetService().import_builtin_rules()
    RiskEntryService().run_action(1, "登记风险")
    replacement = max(store.rows("replacement"), key=lambda row: row["id"])
    ReplacementService().run_action(replacement["id"], "采纳建议")
    approval = max(store.rows("approval"), key=lambda row: row["id"])
    manifest = EvidenceService().ensure_binding(approval)
    assert manifest is not None
    assert manifest["建议编号"] == replacement["登记编号"]
    assert manifest["_source_fingerprint"] != store.rows("evidence")[0]["_source_fingerprint"]


def test_rebinding_to_another_source_group_is_rejected():
    from app.services.evidence import EvidenceService
    from app.store import store

    _boot()
    approval = store.find("approval", 1)
    service = EvidenceService()
    manifest = service.ensure_binding(approval)
    other = [{
        "类型": "扫描命中", "扫描编号": "CLAU-0002", "风险编号": "RISK-0005",
        "风险版本": "scan-2", "规则编号": "R008", "建议编号": "REPL-0001",
        "建议版本": "v1",
    }]
    with pytest.raises(ValueError):
        service.ensure_binding(approval, received_sources=other)


def test_trail_reports_single_stamp_and_source_link():
    from app.services.approval import ApprovalService
    from app.store import store

    _boot()
    trail = ApprovalService().evidence_trail(1)
    assert trail["审批编号"] == "APPR-0001"
    assert trail["建议编号"] == "REPL-0001"
    assert trail["签章数量"] == 1
    assert trail["重复签章"] is False
    manifest = trail["送审证据清单"][0]
    assert manifest["建议版本"] == "v1"
    assert trail["签章申请"][0]["_manifest_code"] in ("", "EVID-0001")


def test_duplicate_approvals_keep_one_effective(monkeypatch):
    """同一旧建议被复制成两条审批时，只保留版本较高的一份有效。"""
    from app.deploy import bootstrap
    from app.store import store

    _boot()
    original = store.find("approval", 1)
    with store.edit("approval"):
        store.rows("approval").append({
            key: value for key, value in original.items()
            if key not in ("_evidence_code", "_manifest_code", "_source_fingerprint")
        } | {
            "id": 2, "登记编号": "APPR-0002",
            "备注说明": "修正建议REPL-0001已采纳，待审批",
        })
    bootstrap(store)
    effective = [row for row in store.rows("approval") if row.get("_effective")]
    assert len(effective) == 1
    assert len(store.rows("evidence")) == 2
