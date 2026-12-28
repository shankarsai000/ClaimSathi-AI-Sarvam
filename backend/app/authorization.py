"""
ClaimSathi AI — Multi-Organisation Tenancy & 7-Role RBAC Authorization Guards [S2.2][G-01].
"""

from typing import Any, Callable, Dict, Optional

from fastapi import Depends, HTTPException

from .auth import (
    CANONICAL_ROLES,
    DEFAULT_ORG_ID,
    PRIVILEGED_REVIEWER_ROLES,
    WORKSPACE_ROLES,
    get_current_user,
    get_optional_user,
    get_user_org_id,
    get_user_role,
)
from .config import get_settings
from .database import get_claim, log_audit_event
from .models import ClaimRecord


def require_roles(*allowed_roles: str) -> Callable[..., Any]:
    """Build a FastAPI dependency enforcing that the caller holds one of `allowed_roles`."""
    normalized_allowed = frozenset(r.strip().lower() for r in allowed_roles if r)

    async def _role_dependency(
        current_user: Dict[str, Any] = Depends(get_current_user),
    ) -> Dict[str, Any]:
        role = get_user_role(current_user)
        org_id = get_user_org_id(current_user)
        if role not in WORKSPACE_ROLES or role not in normalized_allowed:
            await log_audit_event(
                user_id=current_user["sub"],
                organisation_id=org_id,
                action="RBAC_ACCESS_DENIED",
                details=(
                    f"User '{current_user['sub']}' with role='{role}' in org='{org_id}' "
                    f"attempted action requiring one of {sorted(normalized_allowed)}."
                ),
                resource_type="rbac",
                outcome="DENIED",
            )
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Access denied: role '{role}' is not authorized for this operation "
                    f"(required: {', '.join(sorted(normalized_allowed))})."
                ),
            )
        return current_user

    return _role_dependency


async def require_privileged_reviewer(
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    """Require an insurer adjuster, surveyor, reviewer, or admin role."""
    role = get_user_role(current_user)
    if role not in PRIVILEGED_REVIEWER_ROLES:
        await log_audit_event(
            user_id=current_user["sub"],
            organisation_id=get_user_org_id(current_user),
            action="ACCESS_DENIED_PRIVILEGED_ENDPOINT",
            details=(
                f"Non-privileged caller '{current_user['sub']}' (role={role}) "
                "attempted privileged reviewer/adjuster endpoint."
            ),
            resource_type="claim",
            outcome="DENIED",
        )
        raise HTTPException(
            status_code=403,
            detail="Access denied: Insurer adjuster, surveyor, reviewer, or admin role required.",
        )
    return current_user


async def authorize_claim_access(
    claim: ClaimRecord,
    current_user: Dict[str, Any],
    *,
    require_write: bool = False,
) -> ClaimRecord:
    """Enforce organisation isolation and 7-role RBAC rules on a fetched ClaimRecord."""
    role = get_user_role(current_user)
    actor_id = current_user["sub"]
    actor_org = get_user_org_id(current_user)
    claim_org = claim.organisation_id or DEFAULT_ORG_ID

    if role == "platform_admin":
        return claim

    if claim_org != actor_org:
        await log_audit_event(
            user_id=actor_id,
            organisation_id=actor_org,
            claim_id=claim.id,
            action="CROSS_ORG_ACCESS_DENIED",
            details=(
                f"Cross-organisation access blocked: user '{actor_id}' (org='{actor_org}', role='{role}') "
                f"attempted to access claim '{claim.id}' owned by org='{claim_org}'."
            ),
            resource_type="claim",
            resource_id=claim.id,
            outcome="DENIED",
        )
        raise HTTPException(
            status_code=403,
            detail="Access denied: Claim belongs to a different organisation.",
        )

    if role == "auditor_readonly":
        if require_write:
            await log_audit_event(
                user_id=actor_id,
                organisation_id=actor_org,
                claim_id=claim.id,
                action="READONLY_ROLE_WRITE_DENIED",
                details=f"Read-only auditor '{actor_id}' attempted write on claim '{claim.id}'.",
                resource_type="claim",
                resource_id=claim.id,
                outcome="DENIED",
            )
            raise HTTPException(
                status_code=403,
                detail="Access denied: Read-only auditors cannot modify claims.",
            )
        return claim

    if role in PRIVILEGED_REVIEWER_ROLES or role == "filer":
        return claim

    if role == "claimant":
        if claim.customer_id != actor_id:
            await log_audit_event(
                user_id=actor_id,
                organisation_id=actor_org,
                claim_id=claim.id,
                action="ACCESS_DENIED",
                details=f"Unauthorized cross-customer access attempt on claim {claim.id} by {actor_id}.",
                resource_type="claim",
                resource_id=claim.id,
                outcome="DENIED",
            )
            raise HTTPException(
                status_code=403,
                detail="Access denied: You do not have permission to access another customer's claim.",
            )
        return claim

    raise HTTPException(status_code=403, detail=f"Access denied for role '{role}'.")


async def get_org_scoped_claim(
    claim_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
    require_write: bool = False,
) -> ClaimRecord:
    """Resolve a claim by ID and enforce caller's organisation tenancy & role."""
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")
    return await authorize_claim_access(claim, current_user, require_write=require_write)


async def get_authorized_claim(
    claim_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> ClaimRecord:
    """Require authentication and authorise access via organisation + role rules."""
    return await get_org_scoped_claim(claim_id, current_user=current_user, require_write=False)


async def get_authorized_claim_or_demo(
    claim_id: str,
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
) -> ClaimRecord:
    """
    Authorisation dependency for claim endpoints:
    - Authenticated callers undergo full org-scoped 7-role RBAC checks.
    - Unauthenticated callers are always rejected with 401 except explicit non-prod DEMO- ephemeral reads.
    """
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")

    if current_user:
        return await authorize_claim_access(claim, current_user, require_write=False)

    settings = get_settings()
    is_prod = (settings.app_env or "").lower() == "production"
    if not is_prod and claim.id.startswith("DEMO-"):
        return claim

    raise HTTPException(
        status_code=401,
        detail="Authentication required to access this insurance claim.",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def authorize_evidence_verification_access(
    record: Dict[str, Any],
    current_user: Dict[str, Any],
    *,
    require_write: bool = False,
) -> Dict[str, Any]:
    """Enforce organisation tenancy and 7-role RBAC on a 5-stage verification record."""
    role = get_user_role(current_user)
    actor_id = current_user["sub"]
    actor_org = get_user_org_id(current_user)
    rec_org = str(record.get("organisation_id") or DEFAULT_ORG_ID)

    if role == "platform_admin":
        return record

    if rec_org != actor_org:
        await log_audit_event(
            user_id=actor_id,
            organisation_id=actor_org,
            action="CROSS_ORG_ACCESS_DENIED",
            details=(
                f"Cross-organisation evidence access blocked: user '{actor_id}' (org='{actor_org}') "
                f"attempted to access verification '{record.get('id')}' owned by org='{rec_org}'."
            ),
            resource_type="evidence_verification",
            resource_id=str(record.get("id") or ""),
            outcome="DENIED",
        )
        raise HTTPException(
            status_code=403,
            detail="Access denied: Verification record belongs to a different organisation.",
        )

    if role == "auditor_readonly":
        if require_write:
            await log_audit_event(
                user_id=actor_id,
                organisation_id=actor_org,
                action="READONLY_ROLE_WRITE_DENIED",
                details=f"Read-only auditor '{actor_id}' attempted write on verification '{record.get('id')}'.",
                resource_type="evidence_verification",
                resource_id=str(record.get("id") or ""),
                outcome="DENIED",
            )
            raise HTTPException(
                status_code=403,
                detail="Access denied: Read-only auditors cannot modify evidence verifications.",
            )
        return record

    if role in PRIVILEGED_REVIEWER_ROLES:
        return record

    if role == "claimant":
        owner_id = str(record.get("created_by_user_id") or "")
        if owner_id != actor_id:
            await log_audit_event(
                user_id=actor_id,
                organisation_id=actor_org,
                action="ACCESS_DENIED",
                details=f"Claimant '{actor_id}' attempted access to verification '{record.get('id')}' owned by '{owner_id}'.",
                resource_type="evidence_verification",
                resource_id=str(record.get("id") or ""),
                outcome="DENIED",
            )
            raise HTTPException(
                status_code=403,
                detail="Access denied: You do not have permission to access another customer's evidence verification.",
            )
        return record

    raise HTTPException(status_code=403, detail=f"Access denied for role '{role}'.")
