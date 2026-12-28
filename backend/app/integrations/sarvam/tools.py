"""Allowlisted tool registry & guarded executor for Sarvam 105B tool calls.

Security invariants:
- ONLY explicitly allowlisted read/prompt-generation tools may be proposed or executed.
- The LLM can NEVER directly access PostgreSQL, mutate claim status, bypass the state machine,
  change financial estimates, approve/reject claims, or alter evidence-ledger entries.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, ValidationError

from .schemas import SarvamToolCall

# Explicitly forbidden operations kept here as an auditable deny-by-design reference.
FORBIDDEN_TOOL_NAMES = frozenset(
    {
        "sql_query",
        "execute_sql",
        "approve_claim",
        "reject_claim",
        "update_claim_status",
        "update_estimate",
        "sign_ledger",
        "delete_evidence",
        "modify_ledger",
    }
)


class RequestMissingFieldArgs(BaseModel):
    field_name: Literal[
        "policy_reference",
        "vehicle_type",
        "vehicle_make_model",
        "incident_location",
        "incident_date",
        "damage_description",
    ]
    language: str = Field(default="en-IN", pattern=r"^(en-IN|hi-IN|kn-IN|te-IN|ta-IN)$")


class ProposeReadbackArgs(BaseModel):
    language: str = Field(default="en-IN", pattern=r"^(en-IN|hi-IN|kn-IN|te-IN|ta-IN)$")
    fields: Dict[str, Optional[str]] = Field(default_factory=dict)


ALLOWLISTED_TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "request_missing_field": {
        "type": "function",
        "function": {
            "name": "request_missing_field",
            "description": "Suggest asking the claimant for one still-missing core intake field.",
            "parameters": {
                "type": "object",
                "properties": {
                    "field_name": {
                        "type": "string",
                        "enum": [
                            "policy_reference",
                            "vehicle_type",
                            "vehicle_make_model",
                            "incident_location",
                            "incident_date",
                            "damage_description",
                        ],
                    },
                    "language": {
                        "type": "string",
                        "enum": ["en-IN", "hi-IN", "kn-IN", "te-IN", "ta-IN"],
                    },
                },
                "required": ["field_name"],
                "additionalProperties": False,
            },
        },
    },
    "propose_readback": {
        "type": "function",
        "function": {
            "name": "propose_readback",
            "description": "Propose a read-back confirmation summary for fields already captured.",
            "parameters": {
                "type": "object",
                "properties": {
                    "language": {
                        "type": "string",
                        "enum": ["en-IN", "hi-IN", "kn-IN", "te-IN", "ta-IN"],
                    },
                    "fields": {
                        "type": "object",
                        "additionalProperties": {"type": ["string", "null"]},
                    },
                },
                "required": ["language"],
                "additionalProperties": False,
            },
        },
    },
}

_ARG_VALIDATORS: Dict[str, type[BaseModel]] = {
    "request_missing_field": RequestMissingFieldArgs,
    "propose_readback": ProposeReadbackArgs,
}


def get_allowlisted_tool_definitions() -> List[Dict[str, Any]]:
    """Return JSON function tool definitions safe to pass to Sarvam Chat Completions V2."""
    return list(ALLOWLISTED_TOOL_SCHEMAS.values())


class ToolRejectedError(ValueError):
    """Raised when the model attempts an unallowlisted tool or invalid arguments."""


def validate_tool_call(call: SarvamToolCall) -> BaseModel:
    """Validate tool name against the allowlist and validate its argument payload."""
    name = (call.name or "").strip()
    if name in FORBIDDEN_TOOL_NAMES or name not in ALLOWLISTED_TOOL_SCHEMAS:
        raise ToolRejectedError(f"Tool '{name}' is not allowlisted for backend execution.")
    model_cls = _ARG_VALIDATORS[name]
    try:
        return model_cls.model_validate(call.arguments or {})
    except ValidationError as exc:
        raise ToolRejectedError(
            f"Invalid arguments for tool '{name}': {exc.error_count()} validation error(s)."
        ) from None


def execute_allowlisted_tool(
    call: SarvamToolCall,
    *,
    authorized: bool = True,
    known_fields: Optional[Dict[str, Optional[str]]] = None,
) -> Dict[str, Any]:
    """Execute a validated allowlisted non-mutating tool proposal.

    `authorized` must be verified by the calling FastAPI endpoint / service layer.
    """
    if not authorized:
        raise ToolRejectedError("Caller is not authorized to execute tool calls.")
    validated = validate_tool_call(call)
    if call.name == "request_missing_field":
        assert isinstance(validated, RequestMissingFieldArgs)
        return {
            "tool": call.name,
            "action": "ask_missing_field",
            "field_name": validated.field_name,
            "language": validated.language,
            "mutated_state": False,
        }
    assert isinstance(validated, ProposeReadbackArgs)
    # Only include fields already present in known_fields to prevent hallucinated readback values.
    safe_fields = {
        k: v for k, v in (known_fields or {}).items() if v is not None and str(v).strip()
    }
    return {
        "tool": call.name,
        "action": "propose_readback",
        "language": validated.language,
        "fields": safe_fields,
        "mutated_state": False,
    }
