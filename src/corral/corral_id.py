"""Stateless unified Corral session IDs (<runtime>:<8-char Crockford Base32>)."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping

CROCKFORD_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"
_CROCKFORD_NORMALIZE = str.maketrans({"i": "1", "l": "1", "o": "0"})
CORRAL_ID_SUFFIX_LEN = 8


def derive_corral_id(runtime_id: str | None, session_id: str | None) -> str:
    """Derive the deterministic Corral ID (``<runtime>:<8-char Crockford Base32>``).

    Returns an empty string when either side is missing or ``runtime_id == "shell"``.
    Uses the top 40 bits of SHA-256(``"<runtime>:<id>"``) encoded in lowercase
    Crockford Base32 so Python and Swift clients produce identical values offline.
    """
    rt = str(runtime_id or "").strip().lower()
    sid = str(session_id or "").strip()
    if not rt or not sid or rt == "shell":
        return ""
    digest = hashlib.sha256(f"{rt}:{sid}".encode()).digest()
    value = int.from_bytes(digest[:5], "big")
    suffix = "".join(
        CROCKFORD_ALPHABET[(value >> shift) & 0x1F]
        for shift in (35, 30, 25, 20, 15, 10, 5, 0)
    )
    return f"{rt}:{suffix}"


def corral_id_for_session(session: Mapping[str, object]) -> str:
    """Return the Corral ID for a scanned/hosted session dict, or ``""`` if unavailable.

    Provisional placeholders (before the runtime writes a real native session ID)
    and free shell panes return ``""`` so users never copy an ephemeral ID.
    """
    if session.get("provisional"):
        return ""
    rt = session.get("source") or session.get("runtime")
    sid = session.get("id")
    return derive_corral_id(
        str(rt) if rt is not None else None,
        str(sid) if sid is not None else None,
    )


def _normalize_suffix(raw: str) -> str:
    cleaned = raw.replace("-", "")
    if len(cleaned) != CORRAL_ID_SUFFIX_LEN:
        return cleaned
    return cleaned.translate(_CROCKFORD_NORMALIZE)


def normalize_corral_id(raw: str | None) -> str:
    """Normalize user input for Corral ID matching (lowercase, Crockford aliases)."""
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    if ":" in text:
        rt, _, suffix = text.partition(":")
        rt = rt.strip()
        norm_suffix = _normalize_suffix(suffix.strip())
        return f"{rt}:{norm_suffix}" if rt and norm_suffix else ""
    return _normalize_suffix(text)


def equivalent_session_refs(left: str | None, right: str | None) -> bool:
    """Compare full refs, including the native-to-Corral alias across upgrades."""
    if left == right:
        return True
    if not left or not right:
        return False
    normalized_left, normalized_right = normalize_corral_id(left), normalize_corral_id(right)
    _, sep, suffix = normalized_left.partition(":")
    if (sep and normalized_left == normalized_right and len(suffix) == CORRAL_ID_SUFFIX_LEN
            and all(char in CROCKFORD_ALPHABET for char in suffix)):
        return True
    for native, compact in ((left, right), (right, left)):
        runtime, _, sid = native.partition(":")
        if not sid:
            continue
        derived = derive_corral_id(runtime, sid)
        if derived and derived == normalize_corral_id(compact):
            return True
    return False


def matches_corral_id(session: Mapping[str, object], ident: str | None) -> bool:
    """Return True when ``ident`` matches the session's derived Corral ID."""
    cid = corral_id_for_session(session)
    if not cid:
        return False
    norm = normalize_corral_id(ident)
    if not norm:
        return False
    if ":" in norm:
        return cid == norm
    return len(norm) == CORRAL_ID_SUFFIX_LEN and cid.partition(":")[2] == norm
