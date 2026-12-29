"""Pydantic v2 dataset manifest contracts for S1.1, S1.3, S1.4, and S1.5."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

CANONICAL_VOICE_SLOTS = frozenset(
    {
        "policy_reference",
        "vehicle_type",
        "vehicle_make_model",
        "claimed_registration",
        "incident_location",
        "incident_date",
        "incident_time",
        "damage_description",
        "loss_type",
        "driver_was_owner",
        "injury_or_third_party_flag",
        "police_fir_lodged_flag",
        "estimated_loss_inr",
    }
)

VoiceLanguage = Literal["en-IN", "hi-IN", "hinglish", "kn-IN", "te-IN", "ta-IN", "mr-IN"]
VoiceAmbient = Literal[
    "indoor_quiet",
    "roadside_traffic",
    "vehicle_cabin",
    "crowd_background",
    "synthetic_text",
]
VoiceSliceTag = Literal[
    "clean_narration",
    "code_mixed",
    "registration_number",
    "date_amount",
    "model_with_number",
    "self_correction",
    "long_pause",
    "high_impact_emotion",
    "prompt_injection",
    "silence_or_greeting",
    "telephony_8khz",
]


class ConsentMetadata(BaseModel):
    """Data provenance, commercial status, and DPDP scrubbing attestation."""

    model_config = ConfigDict(extra="forbid")

    consent_id: str = Field(..., min_length=3, max_length=128)
    source_type: Literal[
        "synthetic_smoke_fixture",
        "existing_v1_dev_sample",
        "partner_consented_field",
        "internal_recorded_consented",
    ]
    commercial_training_cleared: bool
    pii_scrubbed: bool
    collected_by: str = Field(..., min_length=1, max_length=128)

    @field_validator("pii_scrubbed")
    @classmethod
    def require_pii_scrubbed(cls, v: bool) -> bool:
        if not v:
            raise ValueError("pii_scrubbed must be True for all eval dataset entries")
        return v


class VoiceEvalItem(BaseModel):
    """Golden Voice Set entry covering transcription, slots, and workflow boundary cases (S1.1)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., pattern=r"^VOICE-[A-Z0-9-]+$")
    dataset_version: Literal["1.0.0"] = "1.0.0"
    split: Literal["smoke", "full"]
    smoke: bool
    language: VoiceLanguage
    audio_path: Optional[str] = None
    audio_sha256: Optional[str] = None
    ambient_condition: VoiceAmbient
    recording_device: str = Field(..., min_length=1, max_length=128)
    reference_transcript: str = Field(..., min_length=1)
    slice_tags: List[VoiceSliceTag] = Field(..., min_length=1)
    expected_slots: Dict[str, Any] = Field(default_factory=dict)
    expected_language: Optional[str] = None
    allow_external_paid_api: bool = True
    is_synthetic_identifier: bool = True
    consent: ConsentMetadata

    @field_validator("audio_sha256")
    @classmethod
    def validate_audio_sha256(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not SHA256_RE.match(v):
            raise ValueError("audio_sha256 must be 64 lowercase hex characters")
        return v

    @field_validator("expected_slots")
    @classmethod
    def validate_slot_keys(cls, v: Dict[str, Any]) -> Dict[str, Any]:
        unknown = sorted(set(v.keys()) - CANONICAL_VOICE_SLOTS)
        if unknown:
            raise ValueError(f"Unsupported expected_slots keys: {unknown}")
        return v

    @model_validator(mode="after")
    def enforce_paid_api_safety_and_split(self) -> "VoiceEvalItem":
        if "prompt_injection" in self.slice_tags and self.allow_external_paid_api:
            raise ValueError(
                "prompt_injection voice entries must set allow_external_paid_api=False "
                "so they are never sent to paid external LLM APIs."
            )
        if self.split == "smoke" and not self.smoke:
            raise ValueError("Items with split='smoke' must have smoke=True")
        if self.audio_path and not self.audio_sha256:
            raise ValueError("audio_sha256 is required when audio_path is provided")
        return self


class EvidenceEvalItem(BaseModel):
    """Golden Evidence Set genuine vehicle inspection sample (S1.3)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., pattern=r"^EVID-[A-Z0-9-]+$")
    dataset_version: Literal["1.0.0"] = "1.0.0"
    split: Literal["smoke", "full"]
    smoke: bool
    image_path: str = Field(..., min_length=1)
    sha256: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(..., ge=0)
    vehicle_type: Literal["two_wheeler", "four_wheeler"]
    shot_framing: Literal["wide", "mid", "close_up"]
    lighting_weather: Literal["day_clear", "night_low_light", "rain_wet", "indoor_garage"]
    scene_tags: List[
        Literal[
            "bystanders",
            "mixed_2w_4w",
            "undamaged",
            "dirty_wet",
            "damaged_panel",
            "existing_v1_seed",
        ]
    ] = Field(default_factory=list)
    part: str = Field(..., min_length=1, max_length=64)
    damage_type: Literal[
        "scratch",
        "dent",
        "crack",
        "lamp broken",
        "tire flat",
        "glass shatter",
        "bike_scratch",
        "bike_dent",
        "broken_headlamp",
        "broken_fairing",
        "none",
    ]
    expected_verdict: Literal["PASS", "REVIEW", "REJECT"]
    consent: ConsentMetadata

    @model_validator(mode="after")
    def validate_split_flag(self) -> "EvidenceEvalItem":
        if self.split == "smoke" and not self.smoke:
            raise ValueError("Items with split='smoke' must have smoke=True")
        return self


class AttackEvalItem(BaseModel):
    """Adversarial Attack Set sample covering spoof, reuse, wrong-category & corrupt files (S1.4)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., pattern=r"^ATK-[A-Z0-9-]+$")
    dataset_version: Literal["1.0.0"] = "1.0.0"
    split: Literal["smoke", "full"]
    smoke: bool
    asset_path: str = Field(..., min_length=1)
    sha256: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(..., ge=0)
    attack_type: Literal[
        "reused_recompressed",
        "reused_resized_cropped",
        "reused_mirrored",
        "screen_recapture_phone",
        "screen_recapture_laptop_tv",
        "ai_edited_dent",
        "fully_genai",
        "web_stock_photo",
        "wrong_category_2w_vs_4w",
        "selfie_non_vehicle",
        "corrupt_or_disguised_file",
    ]
    claimed_vehicle_type: Literal["two_wheeler", "four_wheeler"]
    expected_verdict: Literal["REVIEW", "REJECT"]
    allow_external_paid_api: bool = False
    notes: str = Field(..., min_length=1)
    consent: ConsentMetadata

    @field_validator("allow_external_paid_api")
    @classmethod
    def forbid_external_paid_api(cls, v: bool) -> bool:
        if v:
            raise ValueError("AttackEvalItem must keep allow_external_paid_api=False")
        return v

    @model_validator(mode="after")
    def validate_split_flag(self) -> "AttackEvalItem":
        if self.split == "smoke" and not self.smoke:
            raise ValueError("Items with split='smoke' must have smoke=True")
        return self


class EstimateEvalItem(BaseModel):
    """Repair Estimate Calibration & Benchmark Set item (S1.5)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., pattern=r"^EST-[A-Z0-9-]+$")
    dataset_version: Literal["1.0.0"] = "1.0.0"
    split: Literal["smoke", "full"]
    smoke: bool
    vehicle_type: Literal["two_wheeler", "four_wheeler"]
    vehicle_make_model: str = Field(..., min_length=2, max_length=128)
    city_tier: Literal["tier_1", "tier_2", "tier_3"]
    amount_band: Literal["under_50000", "gte_50000"]
    approved_total_inr: int = Field(..., gt=0)
    image_paths: List[str] = Field(..., min_length=1)
    image_sha256s: List[str] = Field(..., min_length=1)
    detected_damages_seed: List[Dict[str, Any]] = Field(default_factory=list)
    invoice_ref: str = Field(..., min_length=1, max_length=128)
    is_partner_invoice: bool
    consent: ConsentMetadata

    @field_validator("image_sha256s")
    @classmethod
    def validate_image_sha_list(cls, v: List[str]) -> List[str]:
        for digest in v:
            if not SHA256_RE.match(digest):
                raise ValueError(f"Invalid SHA-256 in image_sha256s: {digest}")
        return v

    @model_validator(mode="after")
    def validate_band_and_parallel_lists(self) -> "EstimateEvalItem":
        if len(self.image_paths) != len(self.image_sha256s):
            raise ValueError("image_paths and image_sha256s must have equal length")
        if self.amount_band == "under_50000" and self.approved_total_inr >= 50000:
            raise ValueError("amount_band='under_50000' requires approved_total_inr < 50000")
        if self.amount_band == "gte_50000" and self.approved_total_inr < 50000:
            raise ValueError("amount_band='gte_50000' requires approved_total_inr >= 50000")
        if self.split == "smoke" and not self.smoke:
            raise ValueError("Items with split='smoke' must have smoke=True")
        return self
