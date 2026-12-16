"""
Proof that a request reached the runtime through CloudFront. The assistant
origin (Terraform/cloudfront.tf) sends ORIGIN_HEADER carrying a secret on
every request; the runtime holds only the secret's SHA-256 in
ASSISTANT_ORIGIN_SECRET_SHA256, comma-separated so a rotation can accept the
old and new secret at once. With ASSISTANT_REQUIRE_ORIGIN=true a request
without a matching header is rejected before the turn starts; otherwise the
turn log records whether it matched.
"""
from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping

ORIGIN_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Origin-Verify"

REJECTED = {"type": "error", "code": "origin_rejected", "message": "This request was not accepted."}


def accepted_hashes(env: Mapping[str, str]) -> tuple[str, ...]:
    raw = env.get("ASSISTANT_ORIGIN_SECRET_SHA256", "")
    return tuple(h.strip().lower() for h in raw.split(",") if h.strip())


def required(env: Mapping[str, str]) -> bool:
    return env.get("ASSISTANT_REQUIRE_ORIGIN", "").strip().lower() == "true"


def _header(headers: Mapping[str, str], name: str) -> str | None:
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return None


def verified(headers: Mapping[str, str] | None, hashes: tuple[str, ...]) -> bool:
    value = _header(headers or {}, ORIGIN_HEADER)
    if not value or not hashes:
        return False
    digest = hashlib.sha256(value.encode()).hexdigest()
    # Every hash is compared, so the time taken doesn't say which one matched.
    matched = False
    for accepted in hashes:
        matched |= hmac.compare_digest(digest, accepted)
    return matched
