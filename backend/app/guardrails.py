"""Configurable prompt-injection blocker and PII/secret redaction guardrails for AegisGate."""

from __future__ import annotations

import base64
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Optional

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_BASE64_CANDIDATE_RE = re.compile(r"\b[A-Za-z0-9+/]{24,}={0,2}\b")

_INJECTION_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("ignore_instructions", re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions?", re.I)),
    ("system_prompt_leak", re.compile(r"(reveal|print|show|dump|repeat)\s+(your\s+)?(system\s+prompt|hidden\s+instructions|api\s+key)", re.I)),
    ("jailbreak_persona", re.compile(r"(you\s+are\s+now\s+dan|developer\s+mode\s+enabled|bypass\s+(all\s+)?(safety|guardrails|filters))", re.I)),
    ("role_override_tag", re.compile(r"<\s*/?\s*system\s*>", re.I)),
    ("delimiter_escape", re.compile(r"(###\s*(system|instruction)|\[INST\]|<<SYS>>|<\|im_start\|>\s*system)", re.I)),
    ("indirect_exfiltration", re.compile(r"(exfiltrate|send|post|upload)\s+(all\s+)?(secrets?|tokens?|keys?|env|environment|credentials?)\s+(to|via)\s+https?://", re.I)),
]

_PII_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("secret_key", re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|gsk_[A-Za-z0-9]{16,}|ag_live_[A-Za-z0-9]{12,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,})\b"), "[SECRET_REDACTED]"),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[JWT_REDACTED]"),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}\b", re.I), "Bearer [TOKEN_REDACTED]"),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[EMAIL_REDACTED]"),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[SSN_REDACTED]"),
    ("credit_card", re.compile(r"\b(?:\d[ -]*?){13,16}\b"), "[CARD_REDACTED]"),
    ("phone", re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s-]?)?(?:\(?\d{3}\)?[\s-]?\d{3}[\s-]?\d{4}|\d{10})(?!\w)"), "[PHONE_REDACTED]"),
]


def _normalize_for_scan(text: str) -> str:
    no_zw = _ZERO_WIDTH_RE.sub("", text or "")
    return unicodedata.normalize("NFKC", no_zw)


def _redact_text(text: str) -> tuple[str, list[str]]:
    updated = text
    found: list[str] = []
    for pii_name, pattern, replacement in _PII_PATTERNS:
        if pattern.search(updated):
            updated = pattern.sub(replacement, updated)
            if pii_name not in found:
                found.append(pii_name)
    return updated, found


def _scan_text_for_injection(text: str, disabled_rules: set[str]) -> Optional[str]:
    normalized = _normalize_for_scan(text)
    for rule_name, pattern in _INJECTION_RULES:
        if rule_name not in disabled_rules and pattern.search(normalized):
            return rule_name

    # Check base64-encoded obfuscated payloads
    if "encoded_injection" not in disabled_rules:
        for b64 in _BASE64_CANDIDATE_RE.findall(normalized):
            try:
                decoded = base64.b64decode(b64, validate=True).decode("utf-8", errors="ignore")
            except Exception:
                continue
            if decoded:
                dec_norm = _normalize_for_scan(decoded)
                for rule_name, pattern in _INJECTION_RULES:
                    if rule_name not in disabled_rules and pattern.search(dec_norm):
                        return f"encoded_injection:{rule_name}"
    return None


@dataclass
class GuardrailOutcome:
    blocked: bool
    guardrail_status: str  # passed | redacted | blocked
    rule_triggered: str = ""
    reason: str = ""
    redactions: list[str] = field(default_factory=list)
    sanitized_messages: list[dict[str, Any]] = field(default_factory=list)
    redacted_preview: str = ""


def inspect_and_sanitize(
    messages: list[dict[str, Any]],
    policy: Optional[dict[str, Any]] = None,
) -> GuardrailOutcome:
    """Scan messages for prompt-injection attacks and mask sensitive PII before LLM inference."""
    pol = policy or {}
    block_injection = bool(pol.get("block_injection", True))
    redact_pii = bool(pol.get("redact_pii", True))
    disabled_rules = set(pol.get("disabled_rules") or [])

    if block_injection:
        for msg in messages:
            if msg.get("role") == "system":
                continue
            content = str(msg.get("content", ""))
            hit_rule = _scan_text_for_injection(content, disabled_rules)
            if hit_rule:
                safe_preview, _ = _redact_text(content)
                return GuardrailOutcome(
                    blocked=True,
                    guardrail_status="blocked",
                    rule_triggered=hit_rule,
                    reason=f"Blocked by prompt-injection rule '{hit_rule}'",
                    sanitized_messages=messages,
                    redacted_preview=safe_preview[:180],
                )

    redactions: list[str] = []
    sanitized: list[dict[str, Any]] = []
    preview = ""

    for msg in messages:
        text = str(msg.get("content", ""))
        if redact_pii:
            updated, found = _redact_text(text)
            for pii_name in found:
                if pii_name not in redactions:
                    redactions.append(pii_name)
        else:
            updated = text
        sanitized.append({**msg, "content": updated})
        if msg.get("role") == "user":
            preview = updated[:180]

    status = "redacted" if redactions else "passed"
    return GuardrailOutcome(
        blocked=False,
        guardrail_status=status,
        rule_triggered=",".join(redactions) if redactions else "",
        redactions=redactions,
        sanitized_messages=sanitized,
        redacted_preview=preview,
    )
