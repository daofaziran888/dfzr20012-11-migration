"""领域服务注册表：通用资源路由按模块 key 分派到独立业务服务。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.contract import ContractService
from app.services.clause_scanner import ClauseScannerService
from app.services.risk_entry import RiskEntryService
from app.services.replacement import ReplacementService
from app.services.rule_set import RuleSetService
from app.services.template import TemplateService
from app.services.compare import CompareService
from app.services.approval import ApprovalService
from app.services.stamp import StampService
from app.services.evidence import EvidenceService
from app.services.party_info import PartyInfoService
from app.services.archive import ArchiveService
from app.services.expiry import ExpiryService
from app.services.conflict import ConflictService
from app.services.amendment import AmendmentService
from app.services.dispute import DisputeService
from app.services.statistics import StatisticsService
from app.services.external_opinion import ExternalOpinionService
from app.services.knowledge import KnowledgeService

SERVICES: dict[str, BaseModuleService] = {
    "contract": ContractService(),
    "clause_scanner": ClauseScannerService(),
    "risk_entry": RiskEntryService(),
    "replacement": ReplacementService(),
    "rule_set": RuleSetService(),
    "template": TemplateService(),
    "compare": CompareService(),
    "approval": ApprovalService(),
    "stamp": StampService(),
    "evidence": EvidenceService(),
    "party_info": PartyInfoService(),
    "archive": ArchiveService(),
    "expiry": ExpiryService(),
    "conflict": ConflictService(),
    "amendment": AmendmentService(),
    "dispute": DisputeService(),
    "statistics": StatisticsService(),
    "external_opinion": ExternalOpinionService(),
    "knowledge": KnowledgeService(),
}


def service_for(module: str) -> BaseModuleService | None:
    return SERVICES.get(module)
