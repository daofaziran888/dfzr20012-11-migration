"""送审来源专用接口：证据清单、审批核对/恢复与签章来源核对。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services import service_for

router = APIRouter(prefix="/api/submission", tags=["送审来源"])

_CLAIM_FIELDS = (
    "类型", "扫描编号", "风险编号", "风险版本", "规则编号", "建议编号", "建议版本",
)


class SourceClaim(BaseModel):
    """审批实际收到的一条生成来源。"""

    类型: str = "扫描命中"
    扫描编号: str = ""
    风险编号: str = ""
    风险版本: str = ""
    规则编号: str = ""
    建议编号: str = ""
    建议版本: str = ""


class RestorePayload(BaseModel):
    received_sources: list[SourceClaim] = Field(default_factory=list)
    receipt_code: str = ""


class EvidencePayload(BaseModel):
    received_sources: list[SourceClaim] = Field(default_factory=list)


class BindingPayload(BaseModel):
    received_sources: list[SourceClaim] = Field(default_factory=list)


def _evidence():
    service = service_for("evidence")
    if service is None:
        raise HTTPException(status_code=500, detail="送审证据服务未注册")
    return service


def _approval():
    service = service_for("approval")
    if service is None:
        raise HTTPException(status_code=500, detail="审批服务未注册")
    return service


def _claims(payload: list[SourceClaim]) -> list[dict[str, Any]]:
    return [claim.model_dump() for claim in payload]


@router.get("/approvals/{approval_id}")
def approval_trail(approval_id: int) -> dict[str, Any]:
    """旧审批编号 → 原建议 → 送审证据清单 → 实际交给签章的来源。"""
    trail = _approval().evidence_trail(approval_id)
    if not trail.get("审批编号"):
        raise HTTPException(status_code=404, detail=f"审批节点 {approval_id} 不存在")
    return trail


@router.post("/approvals/{approval_id}/evidence")
def bind_evidence(approval_id: int, payload: EvidencePayload) -> dict[str, Any]:
    """固定审批与一组实际收到的生成来源的绑定；同一审批不能改绑。"""
    service = _evidence()
    from app.store import store

    approval = store.find("approval", approval_id)
    if approval is None:
        raise HTTPException(status_code=404, detail=f"审批节点 {approval_id} 不存在")
    try:
        manifest = service.ensure_binding(
            approval, received_sources=_claims(payload.received_sources)
        )
    except ValueError as error:
        return {"ok": False, "message": str(error)}
    if manifest is None:
        return {"ok": False, "message": "无法生成送审证据清单"}
    return {"ok": True, "message": "送审来源已绑定", "entry": manifest}


@router.post("/approvals/{approval_id}/restore")
def restore_approval(approval_id: int, payload: RestorePayload) -> dict[str, Any]:
    """从旧通知恢复尚未结案的审批；未给来源时按历史记录回查。"""
    approval, message = _approval().restore(
        approval_id,
        receipt_code=payload.receipt_code,
        received_sources=_claims(payload.received_sources) or None,
    )
    if approval is None:
        raise HTTPException(status_code=404, detail=message)
    return {"ok": True, "message": message, "entry": approval}


@router.post("/evidence/{evidence_id}/review")
def review_evidence(evidence_id: int) -> dict[str, Any]:
    """审批人按清单核对建议里使用的风险版本。"""
    entry, message = _evidence().review(evidence_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=message)
    return {"ok": True, "message": message, "entry": entry}


@router.get("/approvals/{approval_id}/manifests")
def approval_manifests(approval_id: int) -> dict[str, Any]:
    manifest = _evidence().manifest_for_approval(approval_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail="该审批还没有送审证据清单")
    return manifest


@router.get("/stamps/{stamp_id}/source")
def stamp_source(stamp_id: int) -> dict[str, Any]:
    """签章申请页面重新打开时，核对清单来源与实际签章范围。"""
    result = service_for("stamp").check_source(stamp_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"签章记录 {stamp_id} 不存在")
    return result
