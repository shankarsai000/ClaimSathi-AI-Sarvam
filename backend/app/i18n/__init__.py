"""Authoritative Language Capability Matrix & DPDP Privacy Notices [S3.8][G-15][G-16]."""

from .language_matrix import (
    LANGUAGE_CAPABILITY_MATRIX,
    PRIVACY_NOTICE_VERSION,
    assert_language_enabled,
    get_language_entry,
    get_language_matrix,
    get_privacy_notice,
    is_language_enabled,
    normalize_language_code,
)

__all__ = [
    "LANGUAGE_CAPABILITY_MATRIX",
    "PRIVACY_NOTICE_VERSION",
    "assert_language_enabled",
    "get_language_entry",
    "get_language_matrix",
    "get_privacy_notice",
    "is_language_enabled",
    "normalize_language_code",
]
