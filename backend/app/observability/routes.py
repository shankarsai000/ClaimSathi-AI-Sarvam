"""FastAPI Routers for Prometheus `/metrics` & Admin Cost Dashboard [S2.10][G-17]."""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest

from ..auth import get_user_org_id, get_user_role
from ..authorization import require_roles
from .cost_ledger import get_org_cost_metrics
from .metrics import refresh_queue_depth_gauges

metrics_router = APIRouter(tags=["Observability"])
admin_metrics_router = APIRouter(prefix="/v1/admin", tags=["Admin Cost & Observability"])


@metrics_router.get("/metrics", include_in_schema=False)
async def prometheus_metrics_endpoint():
    """Expose Prometheus metrics (stage latency, queue depth, failures, verdict mix, INR cost)."""
    await refresh_queue_depth_gauges()
    return Response(content=generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)


@admin_metrics_router.get("/cost-metrics")
async def get_admin_cost_metrics_endpoint(
    claim_id: Optional[str] = Query(None, description="Optional claim_id filter"),
    days: int = Query(30, ge=1, le=365, description="Rolling window in days"),
    organisation_id: Optional[str] = Query(None, description="Optional org filter (platform_admin only)"),
    current_user: Dict[str, Any] = Depends(
        require_roles("org_admin", "platform_admin", "adjuster", "reviewer", "auditor_readonly")
    ),
):
    """Return RLS-enforced per-claim and organisation-level INR cost ledger metrics."""
    actor_role = get_user_role(current_user)
    actor_org = get_user_org_id(current_user)
    if organisation_id and organisation_id != actor_org and actor_role != "platform_admin":
        raise HTTPException(
            status_code=403,
            detail="Access denied: Only platform_admin can query another organisation's cost metrics.",
        )
    target_org = organisation_id if (organisation_id and actor_role == "platform_admin") else actor_org
    return await get_org_cost_metrics(
        org_id=target_org,
        actor_id=current_user["sub"],
        actor_role=actor_role,
        claim_id=claim_id,
        days=days,
    )
