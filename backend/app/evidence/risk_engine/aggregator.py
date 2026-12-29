"""
Stage 5: Risk Aggregation Engine (PASS / REVIEW / REJECT) [S3.4][S3.5][G-12][G-13].

Policy Principles:
- `REJECT` means strictly **NOT_USABLE_AS_EVIDENCE** (never "claim rejected").
  Corrupt/invalid files and clear non-vehicle mismatches are quarantined for reviewer visibility.
- Unclear cases route to **`REVIEW`** instead of hard-rejecting:
  - Linked close-up shots (`shot_role="close_up"` with verified `parent_wide_evidence_id`)
    are exempt from needing a standalone whole-vehicle bounding box.
  - Multi-vehicle scenes (both 2W and 4W detected with conf >= 0.30) route to `REVIEW`
    (`MULTI_VEHICLE_SCENE`).
  - Dark / blurry / noisy unclear shots route to `REVIEW` (`UNCLEAR_LOW_QUALITY_SCENE`).
- Fast-track eligibility is blocked for `gallery_upload` and for `delayed_upload=True`.
"""

from typing import Any, Dict, List, Optional

MULTI_VEHICLE_CONF_THRESHOLD = 0.30


def build_localized_retake_prompt(
    reason_code: str,
    claimed_vehicle_type: str = "four_wheeler",
) -> Dict[str, str]:
    """Return plain-language retake guidance in en/hi/kn/te/ta without claiming claim rejection."""
    veh_en = "two-wheeler" if claimed_vehicle_type == "two_wheeler" else "car/vehicle"
    veh_hi = "दोपहिया वाहन" if claimed_vehicle_type == "two_wheeler" else "कार/वाहन"
    veh_kn = "ದ್ವಿಚಕ್ರ ವಾಹನ" if claimed_vehicle_type == "two_wheeler" else "ಕಾರು/ವಾಹನ"
    veh_te = "ద్విచక్ర వాహనం" if claimed_vehicle_type == "two_wheeler" else "కారు/వాహనం"
    veh_ta = "இருசக்கர வாகனம்" if claimed_vehicle_type == "two_wheeler" else "கார்/வாகனம்"

    if reason_code == "STAGE1_INTEGRITY_FAILED":
        return {
            "en": "This file is not usable as evidence (corrupted or unsupported format). Please retake a clear photo using the guided camera.",
            "hi": "यह फ़ाइल साक्ष्य के रूप में उपयोग योग्य नहीं है (खराब या असमर्थित प्रारूप)। कृपया गाइडेड कैमरे से स्पष्ट फ़ोटो दोबारा लें।",
            "kn": "ಈ ಫೈಲ್ ಸಾಕ್ಷ್ಯವಾಗಿ ಬಳಸಲು ಯೋಗ್ಯವಾಗಿಲ್ಲ (ಹಾನಿಯಾದ ಅಥವಾ ಬೆಂಬಲಿಸದ ಸ್ವರೂಪ). ದಯವಿಟ್ಟು ಗೈಡೆಡ್ ಕ್ಯಾಮೆರಾದಲ್ಲಿ ಸ್ಪಷ್ಟ ಫೋಟೋ ಮತ್ತೆ ತೆಗೆಯಿರಿ.",
            "te": "ఈ ఫైల్ ఆధారంగా ఉపయోగించడానికి వీలుకాదు (పాడైన లేదా మద్దతు లేని ఫార్మాట్). దయచేసి గైడెడ్ కెమెరాతో స్పష్టమైన ఫోటో మళ్లీ తీయండి.",
            "ta": "இந்தக் கோப்பை ஆதாரமாகப் பயன்படுத்த முடியாது (சிதைந்த அல்லது ஆதரிக்கப்படாத வடிவம்). வழிகாட்டப்பட்ட கேமரா மூலம் தெளிவான புகைப்படத்தை மீண்டும் எடுக்கவும்.",
        }
    if reason_code == "MULTI_VEHICLE_SCENE":
        return {
            "en": f"Both a bike and a car appeared in this photo, so it has been sent for human review. For faster review, retake showing only your {veh_en}.",
            "hi": f"इस फ़ोटो में बाइक और कार दोनों दिखे हैं, इसलिए इसे समीक्षा के लिए भेजा गया है। तेज़ समीक्षा के लिए केवल अपने {veh_hi} की फ़ोटो लें।",
            "kn": f"ಈ ಫೋಟೋದಲ್ಲಿ ಬೈಕ್ ಮತ್ತು ಕಾರು ಎರಡೂ ಕಾಣುತ್ತಿವೆ, ಆದ್ದರಿಂದ ಇದನ್ನು ಮಾನವ ಪರಿಶೀಲನೆಗೆ ಕಳುಹಿಸಲಾಗಿದೆ. ವೇಗದ ಪರಿಶೀಲನೆಗಾಗಿ ನಿಮ್ಮ {veh_kn} ಮಾತ್ರ ತೋರಿಸಿ.",
            "te": f"ఈ ఫోటోలో బైక్ మరియు కారు రెండూ కనిపించాయి, కాబట్టి ఇది సమీక్షకు పంపబడింది. వేగవంతమైన సమీక్ష కోసం మీ {veh_te} మాత్రమే చూపించి మళ్లీ తీయండి.",
            "ta": f"இந்தப் புகைப்படத்தில் பைக் மற்றும் கார் இரண்டும் உள்ளன, எனவே இது மனித ஆய்வுக்கு அனுப்பப்பட்டுள்ளது. விரைவான ஆய்வுக்கு உங்கள் {veh_ta} மட்டும் தெரியுமாறு எடுக்கவும்.",
        }
    if reason_code == "UNCLEAR_LOW_QUALITY_SCENE":
        return {
            "en": "This photo is too dark, blurry, or noisy to read clearly, so it has been marked for review. Please retake in better light and hold steady.",
            "hi": "यह फ़ोटो बहुत अंधेरी, धुंधली या साफ़ नहीं है, इसलिए इसे समीक्षा के लिए चिह्नित किया गया है। कृपया अच्छी रोशनी में स्थिर रखकर दोबारा फ़ोटो लें।",
            "kn": "ಈ ಫೋಟೋ ತುಂಬಾ ಕತ್ತಲೆ, ಮಸುಕು ಅಥವಾ ಸ್ಪಷ್ಟವಾಗಿಲ್ಲ, ಆದ್ದರಿಂದ ಪರಿಶೀಲನೆಗೆ ಗುರುತಿಸಲಾಗಿದೆ. ದಯವಿಟ್ಟು ಉತ್ತಮ ಬೆಳಕಿನಲ್ಲಿ ಸ್ಥಿರವಾಗಿ ಮತ್ತೆ ಫೋಟೋ ತೆಗೆಯಿರಿ.",
            "te": "ఈ ఫోటో చాలా చీకటిగా, మసకగా లేదా అస్పష్టంగా ఉంది, కాబట్టి సమీక్షకు గుర్తించబడింది. దయచేసి మంచి వెలుతురులో స్థిరంగా పట్టుకుని మళ్లీ తీయండి.",
            "ta": "இந்தப் புகைப்படம் மிகவும் இருட்டாகவோ மங்கலாகவோ தெளிவற்றதாகவோ உள்ளது, எனவே ஆய்வுக்குக் குறிக்கப்பட்டுள்ளது. நல்ல வெளிச்சத்தில் அசையாமல் மீண்டும் எடுக்கவும்.",
        }
    if reason_code == "VEHICLE_CATEGORY_MISMATCH":
        return {
            "en": f"This photo is not usable as evidence because it shows a different vehicle type than your claimed {veh_en}. Please retake a photo of the claimed vehicle.",
            "hi": f"यह फ़ोटो साक्ष्य के रूप में उपयोग योग्य नहीं है क्योंकि इसमें आपके घोषित {veh_hi} से अलग वाहन है। कृपया अपने वाहन की सही फ़ोटो लें।",
            "kn": f"ಈ ಫೋಟೋ ಸಾಕ್ಷ್ಯವಾಗಿ ಬಳಸಲು ಯೋಗ್ಯವಾಗಿಲ್ಲ ಏಕೆಂದರೆ ಇದು ನಿಮ್ಮ {veh_kn} ಗಿಂತ ಬೇರೆ ವಾಹನವನ್ನು ತೋರಿಸುತ್ತದೆ. ದಯವಿಟ್ಟು ಸರಿಯಾದ ವಾಹನದ ಫೋಟೋ ತೆಗೆಯಿರಿ.",
            "te": f"ఈ ఫోటో ఆధారంగా ఉపయోగించడానికి వీలుకాదు ఎందుకంటే ఇందులో మీ {veh_te} కాకుండా వేరే వాహనం ఉంది. దయచేసి సరైన వాహనం ఫోటో తీయండి.",
            "ta": f"இந்தப் புகைப்படத்தை ஆதாரமாகப் பயன்படுத்த முடியாது, ஏனெனில் இதில் உங்கள் {veh_ta} அல்லாத வேறு வாகனம் உள்ளது. சரியான வாகனத்தை மீண்டும் எடுக்கவும்.",
        }
    return {
        "en": f"This photo is not usable as evidence because no clear {veh_en} was visible. Your claim is not rejected — please retake a clear photo of the vehicle and damage.",
        "hi": f"यह फ़ोटो साक्ष्य के रूप में उपयोग योग्य नहीं है क्योंकि स्पष्ट {veh_hi} नहीं दिखा। आपका दावा अस्वीकृत नहीं हुआ है — कृपया वाहन और क्षति की स्पष्ट फ़ोटो दोबारा लें।",
        "kn": f"ಈ ಫೋಟೋ ಸಾಕ್ಷ್ಯವಾಗಿ ಬಳಸಲು ಯೋಗ್ಯವಾಗಿಲ್ಲ ಏಕೆಂದರೆ ಸ್ಪಷ್ಟವಾದ {veh_kn} ಕಾಣಲಿಲ್ಲ. ನಿಮ್ಮ ಕ್ಲೈಮ್ ತಿರಸ್ಕರಿಸಿಲ್ಲ — ದಯವಿಟ್ಟು ವಾಹನ ಮತ್ತು ಹಾನಿಯ ಸ್ಪಷ್ಟ ಫೋಟೋ ಮತ್ತೆ ತೆಗೆಯಿರಿ.",
        "te": f"ఈ ఫోటో ఆధారంగా ఉపయోగించడానికి వీలుకాదు ఎందుకంటే స్పష్టమైన {veh_te} కనిపించలేదు. మీ క్లెయిమ్ తిరస్కరించబడలేదు — దయచేసి వాహనం మరియు నష్టం యొక్క స్పష్టమైన ఫోటో మళ్లీ తీయండి.",
        "ta": f"இந்தப் புகைப்படத்தை ஆதாரமாகப் பயன்படுத்த முடியாது, ஏனெனில் தெளிவான {veh_ta} தெரியவில்லை. உங்கள் கோரிக்கை நிராகரிக்கப்படவில்லை — வாகனம் மற்றும் சேதத்தின் தெளிவான புகைப்படத்தை மீண்டும் எடுக்கவும்.",
    }


def _fast_track_evaluation(capture_source: str, delayed_upload: bool) -> tuple[bool, List[str]]:
    blocks: List[str] = []
    if (capture_source or "gallery_upload") != "live_camera":
        blocks.append("GALLERY_UPLOAD_NOT_FAST_TRACK")
    if delayed_upload:
        blocks.append("DELAYED_UPLOAD_EXCEEDS_THRESHOLD")
    return len(blocks) == 0, blocks


def aggregate_risk(
    stage1: Dict[str, Any],
    stage2: Dict[str, Any] | None = None,
    stage3_vehicle: Dict[str, Any] | None = None,
    stage3_damage: Dict[str, Any] | None = None,
    context_valid: bool = False,
    stage4_spoof: Dict[str, Any] | None = None,
    claimed_vehicle_type: str = "four_wheeler",
    detected_vehicle_category: str = "unknown",
    vehicle_category_mismatch: bool = False,
    *,
    shot_role: Optional[str] = None,
    parent_wide_evidence_id: Optional[str] = None,
    parent_wide_verified: bool = False,
    capture_source: str = "gallery_upload",
    delayed_upload: bool = False,
    upload_delay_seconds: Optional[int] = None,
    image_quality: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Aggregate Stages 1-4 signals into final decision ('PASS', 'REVIEW', 'REJECT') and policy metadata."""
    reasons: List[str] = []
    ft_ok, ft_blocks = _fast_track_evaluation(capture_source, delayed_upload)

    # 1. Stage 1 Technical / Integrity Failure -> REJECT (NOT_USABLE_AS_EVIDENCE + Quarantine)
    if not stage1.get("stage1_passed", False):
        error_reason = stage1.get("error_reason") or "File failed Stage 1 integrity verification"
        reasons.append(error_reason)
        return {
            "decision": "REJECT",
            "verdict_meaning": "NOT_USABLE_AS_EVIDENCE",
            "reasons": reasons,
            "requires_human_review": False,
            "quarantined": True,
            "quarantine_reason_code": "STAGE1_INTEGRITY_FAILED",
            "fast_track_eligible": False,
            "fast_track_block_reasons": list(dict.fromkeys(ft_blocks + ["STAGE1_INTEGRITY_FAILED"])),
            "retake_prompt": build_localized_retake_prompt("STAGE1_INTEGRITY_FAILED", claimed_vehicle_type),
        }

    s3v = stage3_vehicle or {}
    two_w_conf = float(s3v.get("two_wheeler_max_confidence", 0.0))
    four_w_conf = float(s3v.get("four_wheeler_max_confidence", 0.0))
    is_multi_vehicle_scene = (
        two_w_conf >= MULTI_VEHICLE_CONF_THRESHOLD and four_w_conf >= MULTI_VEHICLE_CONF_THRESHOLD
    )

    # 2. Multi-Vehicle Scene (bike AND car in frame) -> REVIEW (never hard REJECT) [S3.5]
    if is_multi_vehicle_scene:
        reasons.append(
            f"MULTI_VEHICLE_SCENE: Both a two-wheeler (conf={two_w_conf:.2f}) and a four-wheeler "
            f"(conf={four_w_conf:.2f}) were detected in frame; routed for human review."
        )
        return {
            "decision": "REVIEW",
            "verdict_meaning": "HUMAN_REVIEW_REQUIRED",
            "reasons": reasons,
            "requires_human_review": True,
            "quarantined": False,
            "quarantine_reason_code": None,
            "fast_track_eligible": False,
            "fast_track_block_reasons": list(dict.fromkeys(ft_blocks + ["MULTI_VEHICLE_SCENE"])),
            "retake_prompt": build_localized_retake_prompt("MULTI_VEHICLE_SCENE", claimed_vehicle_type),
        }

    # 3. Single-Vehicle Category Mismatch (Two-Wheeler vs Four-Wheeler) -> REJECT (NOT_USABLE_AS_EVIDENCE)
    if vehicle_category_mismatch:
        reasons.append(
            f"VEHICLE_CATEGORY_MISMATCH: Claimed {claimed_vehicle_type} but uploaded image contains a {detected_vehicle_category}."
        )
        return {
            "decision": "REJECT",
            "verdict_meaning": "NOT_USABLE_AS_EVIDENCE",
            "reasons": reasons,
            "requires_human_review": False,
            "quarantined": True,
            "quarantine_reason_code": "VEHICLE_CATEGORY_MISMATCH",
            "fast_track_eligible": False,
            "fast_track_block_reasons": list(dict.fromkeys(ft_blocks + ["VEHICLE_CATEGORY_MISMATCH"])),
            "retake_prompt": build_localized_retake_prompt("VEHICLE_CATEGORY_MISMATCH", claimed_vehicle_type),
        }

    # 4. Linked Close-Up Exemption: exempt from requiring standalone whole-vehicle detection [S3.4][S3.5]
    linked_closeup_exempt = (
        (shot_role or "").strip().lower() == "close_up"
        and bool(parent_wide_evidence_id)
        and bool(parent_wide_verified)
    )
    effective_context_valid = bool(context_valid or linked_closeup_exempt)

    # 5. Unclear / Dark / Blurry / Noisy Shot without explicit person/object -> REVIEW (not REJECT) [S3.5]
    quality = image_quality or {}
    is_unclear_quality = bool(quality.get("low_light") or quality.get("blurry") or quality.get("noisy"))
    if (
        not effective_context_valid
        and not s3v.get("person_detected", False)
        and not s3v.get("non_vehicle_subject_detected", False)
        and is_unclear_quality
    ):
        q_tags = [k for k in ("low_light", "blurry", "noisy") if quality.get(k)]
        reasons.append(
            f"UNCLEAR_LOW_QUALITY_SCENE ({', '.join(q_tags)}): Image is unclear; routed for human review instead of rejecting."
        )
        return {
            "decision": "REVIEW",
            "verdict_meaning": "HUMAN_REVIEW_REQUIRED",
            "reasons": reasons,
            "requires_human_review": True,
            "quarantined": False,
            "quarantine_reason_code": None,
            "fast_track_eligible": False,
            "fast_track_block_reasons": list(dict.fromkeys(ft_blocks + ["UNCLEAR_LOW_QUALITY_SCENE"])),
            "retake_prompt": build_localized_retake_prompt("UNCLEAR_LOW_QUALITY_SCENE", claimed_vehicle_type),
        }

    stage2 = stage2 or {}
    stage4_spoof = stage4_spoof or {}
    thresholds = stage4_spoof.get("thresholds", {})
    review_min_spoof_risk = float(thresholds.get("review_min_spoof_risk", 0.25))
    high_risk_flag = float(thresholds.get("high_risk_flag", 0.70))

    spoof_risk = float(stage4_spoof.get("spoof_risk", 0.0))
    predicted_class = stage4_spoof.get("predicted_class", "unknown")

    # 6A. Non-Vehicle Person / Selfie Guard -> REJECT (NOT_USABLE_AS_EVIDENCE) unless high spoof risk
    if not effective_context_valid and s3v.get("person_detected", False) and spoof_risk < high_risk_flag:
        reasons.append(
            "NON_VEHICLE_PERSON_SELFIE_DETECTED: A person/selfie was captured instead of a motor vehicle. Please point the camera at your damaged vehicle."
        )
        return {
            "decision": "REJECT",
            "verdict_meaning": "NOT_USABLE_AS_EVIDENCE",
            "reasons": reasons,
            "requires_human_review": False,
            "quarantined": True,
            "quarantine_reason_code": "NON_VEHICLE_PERSON_SELFIE_DETECTED",
            "fast_track_eligible": False,
            "fast_track_block_reasons": list(dict.fromkeys(ft_blocks + ["NON_VEHICLE_PERSON_SELFIE_DETECTED"])),
            "retake_prompt": build_localized_retake_prompt("NON_VEHICLE_PERSON_SELFIE_DETECTED", claimed_vehicle_type),
        }

    # 6B. Non-Vehicle Object Guard -> REJECT (NOT_USABLE_AS_EVIDENCE) unless high spoof risk
    if not effective_context_valid and s3v.get("non_vehicle_subject_detected", False) and spoof_risk < high_risk_flag:
        obj_names = ", ".join(s3v.get("non_vehicle_subject_names") or ["non-vehicle object"])
        reasons.append(
            f"NON_VEHICLE_OBJECT_DETECTED: A non-vehicle object ({obj_names}) was detected instead of a motor vehicle. Please upload a clear photo of your damaged vehicle."
        )
        return {
            "decision": "REJECT",
            "verdict_meaning": "NOT_USABLE_AS_EVIDENCE",
            "reasons": reasons,
            "requires_human_review": False,
            "quarantined": True,
            "quarantine_reason_code": "NON_VEHICLE_OBJECT_DETECTED",
            "fast_track_eligible": False,
            "fast_track_block_reasons": list(dict.fromkeys(ft_blocks + ["NON_VEHICLE_OBJECT_DETECTED"])),
            "retake_prompt": build_localized_retake_prompt("NON_VEHICLE_OBJECT_DETECTED", claimed_vehicle_type),
        }

    # 6C. Direct Non-Vehicle / Blank / Wall Photo Guard -> REJECT when spoof risk is below fraud threshold
    if not effective_context_valid and spoof_risk < review_min_spoof_risk:
        reasons.append(
            "NO_VEHICLE_DETECTED_REJECTED: No bike, car, or vehicle damage was detected in this image. Please capture or upload a clear photo of your damaged vehicle."
        )
        return {
            "decision": "REJECT",
            "verdict_meaning": "NOT_USABLE_AS_EVIDENCE",
            "reasons": reasons,
            "requires_human_review": False,
            "quarantined": True,
            "quarantine_reason_code": "NO_VEHICLE_DETECTED_REJECTED",
            "fast_track_eligible": False,
            "fast_track_block_reasons": list(dict.fromkeys(ft_blocks + ["NO_VEHICLE_DETECTED_REJECTED"])),
            "retake_prompt": build_localized_retake_prompt("NO_VEHICLE_DETECTED_REJECTED", claimed_vehicle_type),
        }

    review_triggered = False

    # 7A. Stage 4 Spoof Risk Trigger
    if spoof_risk >= review_min_spoof_risk:
        review_triggered = True
        if spoof_risk >= high_risk_flag:
            reasons.append("HIGH_SPOOF_RISK")
        reasons.append(f"SPOOF_RISK_THRESHOLD_EXCEEDED ({predicted_class}: {spoof_risk:.4f})")

    # 7B. Stage 3 Vehicle / Damage Context Validation Trigger
    if not effective_context_valid:
        review_triggered = True
        reasons.append("NO_VEHICLE_OR_DAMAGE_DETECTED")

    # 7C. Stage 2 Editing Software EXIF Tag Trigger (missing EXIF does NOT trigger review)
    if stage2.get("editing_software_detected", False):
        review_triggered = True
        sw = stage2.get("software_tag") or "unknown"
        reasons.append(f"EDITING_SOFTWARE_TAG_DETECTED ({sw})")

    if linked_closeup_exempt and not context_valid:
        reasons.append(f"CLOSE_UP_LINKED_TO_WIDE_SHOT ({parent_wide_evidence_id})")

    if review_triggered:
        return {
            "decision": "REVIEW",
            "verdict_meaning": "HUMAN_REVIEW_REQUIRED",
            "reasons": reasons,
            "requires_human_review": True,
            "quarantined": False,
            "quarantine_reason_code": None,
            "fast_track_eligible": False,
            "fast_track_block_reasons": list(dict.fromkeys(ft_blocks + ["HUMAN_REVIEW_REQUIRED"])),
            "retake_prompt": None,
        }

    # 8. All checks passed
    if not reasons:
        reasons.append("File integrity verified, vehicle/damage context present, and visual spoof risk within safe bounds")
    return {
        "decision": "PASS",
        "verdict_meaning": "USABLE_AS_EVIDENCE",
        "reasons": reasons,
        "requires_human_review": False,
        "quarantined": False,
        "quarantine_reason_code": None,
        "fast_track_eligible": ft_ok,
        "fast_track_block_reasons": ft_blocks,
        "retake_prompt": None,
    }
