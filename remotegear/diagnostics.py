"""Bounded, credential-redacted diagnostics, source integrity, and truncation tracking."""

from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

TRUNCATION_MARKER = "\n[output truncated]"
REDACTION_MARKERS = ("[REDACTED]", "[REDACTED PRIVATE KEY]", "[output truncated]")
DEFAULT_TEXT_LIMIT = 8192
DEFAULT_PAYLOAD_LIMIT = 262144
MIN_PAYLOAD_LIMIT, MAX_PAYLOAD_LIMIT = 16384, 4 * 1024 * 1024
MAX_RECURSION_DEPTH = 64

_payload_limit = DEFAULT_PAYLOAD_LIMIT


def set_payload_limit(limit: int) -> None:
    """Total bytes of one tool response (before MCP framing); set once from configuration at server start."""
    global _payload_limit
    if type(limit) is not int or not MIN_PAYLOAD_LIMIT <= limit <= MAX_PAYLOAD_LIMIT:
        raise ValueError(f"Response limit must be between {MIN_PAYLOAD_LIMIT} and {MAX_PAYLOAD_LIMIT} bytes.")
    _payload_limit = limit


_CONTROL_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_TOKEN_RE = re.compile(
    r"(?:github_pat_|gh[pousr]_)[A-Za-z0-9_]+|"
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|"
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b|"
    r"\bBearer\s+[^\s,;]+",
    re.I,
)
_SOURCE_TOKEN_RE = re.compile(
    r"(?:github_pat_[A-Za-z0-9_]{20,}|"
    r"gh[pousr]_[A-Za-z0-9_]{20,}|"
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|"
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b|"
    r"\bsk-(?:live|test|proj|ant-)?[A-Za-z0-9_-]{20,}\b|"
    r"\bglpat-[A-Za-z0-9_-]{20,}\b|"
    r"\bnpm_[A-Za-z0-9]{20,}\b|"
    r"\bpypi-[A-Za-z0-9_-]{20,}\b|"
    r"\bAIza[0-9A-Za-z_-]{35}\b)"
)
_SOURCE_BEARER_RE = re.compile(r"\b(Bearer\s+)([A-Za-z0-9._~+/-]{20,}=*)")
_HEADER_RE = re.compile(r"(?im)\b(authorization|proxy-authorization|set-cookie|cookie)\s*:[^\r\n]*")
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----[\s\S]*?(?:-----END (?:[A-Z0-9]+ )?PRIVATE KEY-----|$)"
)
_URL_USER_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]{0,32}?://)([^\s/@]+)@")
_URL_WITH_QUERY_RE = re.compile(r"https?://[^\s<>'\"#)\]]+\?[^\s<>'\"#)\]]+", re.I)
_SENSITIVE_QUERY_KEYS = frozenset({
    "token", "access_token", "id_token", "refresh_token", "auth", "sig", "signature",
    "key", "api_key", "apikey", "secret", "client_secret", "password", "passwd", "pwd",
    "credential", "session", "session_id", "jwt", "sas", "sv", "se", "sp", "sr",
    "x-amz-signature", "x-amz-credential", "x-amz-security-token", "private_key",
})
_SECRET_RE = re.compile(
    r"(?i)(?<![\w-])(?=[\w-]*(?:token|secret|password|credential|api[_-]?key))"
    r"((?:[\w-]+)[\"']?\s*[:=]\s*)"
    r"(\"[^\"]*\"|'[^']*'|(?:\[\]|{}|[^\s&;,\}\]]+))"
)
_SOURCE_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(?<![\w-])(?=[\w-]*(?:token|secret|password|passwd|credential|api[_-]?key))"
    r"((?:[\w-]+)\s*[:=]\s*)"
    r"([\"'])([^\"'\r\n]{16,})\2"
)
_SOURCE_UNQUOTED_SECRET_RE = re.compile(
    r"(?i)(?<![\w-])(?=[\w-]*(?:token|secret|password|passwd|credential|api[_-]?key))"
    r"((?:[\w-]+)\s*[:=]\s*)"
    r"([^\s\"'#,;&<>()\[\]{}]{16,})"
)

_PLACEHOLDER_WORDS = (
    "example", "placeholder", "dummy", "changeme", "replace_with", "your_", "your-",
    "<your", "redacted", "sample", "fixture", "not-a-secret", "fake_", "test_",
    "xxxxx", "000000", "1234567890", "abcdef0123",
)

# Machine-consumed structured scalar identifiers that must never be corrupted by regex redaction.
# Preservation is non-recursive and format-validated: free-form strings or nested containers never bypass redaction.
_PROTOCOL_PRESERVE_KEYS = frozenset({
    "base64", "data_uri",
    "approval_token", "confirmation", "confirm",
    "patch_sha256", "blob_sha", "content_sha256", "representation_sha256",
    "tree", "source_tree", "base_tree", "effective_tree", "pr_tree", "merge_tree", "head_tree",
    "head_sha", "base_sha", "expected_head", "expected_base", "new_sha", "old_sha",
    "current_body_digest", "replacement_body_digest", "sha256", "requirements_sha256",
    "cache_key", "idempotency_key", "next_cursor", "workspace_id", "run_id", "plan_id",
    "campaign_id", "artifact_id", "session_id",
})
_HEX_RE = re.compile(r"^[0-9a-fA-F]{32,64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,256}$")
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=_-]+$")
_DATA_URI_RE = re.compile(r"^data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")
_CONFIRM_PHRASE_RE = re.compile(
    r"^(?:publish pp-[0-9a-f]{32}(?: (?:branch|append) [^\s]+)? tree [0-9a-f]{12} patch [0-9a-f]{12}(?: draft-pr)?|"
    r"pr-body [^\s]+ [^\s]+ [^\s]+)$"
)


def _is_valid_protocol_scalar(key: str, value: str) -> bool:
    """Confirm a preserved key actually holds the expected structured scalar format (prevents abuse)."""
    if key not in _PROTOCOL_PRESERVE_KEYS:
        return False
    if "\n" in value or "\r" in value:
        return False
    if key == "base64":
        return bool(value) and bool(_BASE64_RE.fullmatch(value))
    if key == "data_uri":
        return bool(_DATA_URI_RE.fullmatch(value))
    if key in {"confirmation", "confirm"}:
        return len(value) <= 320 and ("-----BEGIN" not in value) and ("://" not in value) and bool(
            _CONFIRM_PHRASE_RE.fullmatch(value) or value.startswith(("publish pp-", "update-pr-body pb-"))
        )
    if key.endswith(("_sha", "_sha256", "_tree", "_digest", "sha256")) or key == "tree":
        return bool(_HEX_RE.fullmatch(value))
    if key == "approval_token":
        return bool(_HEX_RE.fullmatch(value)) or bool(_SAFE_ID_RE.fullmatch(value))
    return bool(_SAFE_ID_RE.fullmatch(value))


def _looks_like_placeholder(value: str) -> bool:
    low = value.strip().lower()
    if not low:
        return True
    if low.startswith(("<", "${", "$", "{{", "%(")) or low.endswith((">", "}", ")")):
        return True
    if any(word in low for word in _PLACEHOLDER_WORDS):
        return True
    if low in {"none", "null", "true", "false", "undefined", "empty", "unset", "secret", "password", "token"}:
        return True
    # Repeated single character or tiny alphabet (e.g. "aaaaaaaaaaaaaaaaaaaa")
    if len(set(low)) <= 3:
        return True
    return False


def _looks_like_real_secret(value: str) -> bool:
    if len(value) < 16 or _looks_like_placeholder(value):
        return False
    if any(ch.isspace() for ch in value):
        return False
    if value.startswith(("http://", "https://", "/", "./", "../")):
        return False
    classes = sum((
        any(c.islower() for c in value),
        any(c.isupper() for c in value),
        any(c.isdigit() for c in value),
        any(not c.isalnum() for c in value),
    ))
    is_hex_like = len(value) >= 32 and all(c in "0123456789abcdefABCDEF" for c in value)
    return classes >= 3 or (classes >= 2 and len(value) >= 24) or is_hex_like


def _redact_env_secrets(text: str, *, min_len: int = 4) -> tuple[str, int]:
    count = 0
    for key, secret in os.environ.items():
        if len(secret) >= min_len and any(
            marker in key.upper()
            for marker in ("TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "PRIVATE_KEY", "API_KEY")
        ):
            if secret in text:
                hits = text.count(secret)
                count += hits
                text = text.replace(secret, "[REDACTED]" + "\n" * secret.count("\n"))
    return text, count


def _redact_url_query(url: str, *, source_mode: bool = False) -> tuple[str, int]:
    base, sep, query = url.partition("?")
    if not sep or not query:
        return url, 0
    pairs = parse_qsl(query, keep_blank_values=True)
    if not pairs:
        return url, 0
    redacted_parts: list[str] = []
    hits = 0
    for raw_pair in query.split("&"):
        k, eq, v = raw_pair.partition("=")
        k_norm = k.strip().lower()
        if eq and k_norm in _SENSITIVE_QUERY_KEYS and v:
            if not source_mode or (len(v) >= 8 and not _looks_like_placeholder(v)):
                redacted_parts.append(f"{k}=[REDACTED]")
                hits += 1
                continue
        redacted_parts.append(raw_pair)
    if hits == 0:
        return url, 0
    return f"{base}?{'&'.join(redacted_parts)}", hits


def redact_text(value: str) -> str:
    """Normalize Unicode, then redact sensitive credentials and control characters in untrusted evidence."""
    text = value.encode("utf-8", errors="replace").decode("utf-8")
    text, _ = _redact_env_secrets(text, min_len=4)
    text = _CONTROL_RE.sub("", text)
    text = _PRIVATE_KEY_RE.sub(
        lambda match: "[REDACTED PRIVATE KEY]" + "\n" * match.group(0).count("\n"),
        text,
    )
    text = _HEADER_RE.sub(lambda m: m.group(1) + ": [REDACTED]", text)
    text = _TOKEN_RE.sub("[REDACTED]", text)
    text = _URL_USER_RE.sub(r"\1[REDACTED]@", text)
    text = _URL_WITH_QUERY_RE.sub(lambda m: _redact_url_query(m.group(0), source_mode=False)[0], text)
    def _sub_secret_text(match: re.Match[str]) -> str:
        val = match.group(2).strip()
        if val in {"[]", "{}", "true", "false", "null", "None", "True", "False", '""', "''"}:
            return match.group(0)
        return f"{match.group(1)}[REDACTED]"

    text = _SECRET_RE.sub(_sub_secret_text, text)
    return text


def redact_source_text(value: str) -> tuple[str, int]:
    """Precision secret redaction for repository source files without corrupting code, docs, or benign URLs.

    Returns (sanitized_text, redaction_count). When redaction_count == 0, the returned text is byte-for-byte
    identical to the UTF-8 normalized source text.
    """
    text = value.encode("utf-8", errors="replace").decode("utf-8")
    total_hits = 0

    text, env_hits = _redact_env_secrets(text, min_len=8)
    total_hits += env_hits

    def _sub_key(match: re.Match[str]) -> str:
        nonlocal total_hits
        total_hits += 1
        return "[REDACTED PRIVATE KEY]" + "\n" * match.group(0).count("\n")

    text = _PRIVATE_KEY_RE.sub(_sub_key, text)

    def _sub_token(match: re.Match[str]) -> str:
        nonlocal total_hits
        if _looks_like_placeholder(match.group(0)):
            return match.group(0)
        total_hits += 1
        return "[REDACTED]"

    text = _SOURCE_TOKEN_RE.sub(_sub_token, text)

    def _sub_bearer(match: re.Match[str]) -> str:
        nonlocal total_hits
        token = match.group(2)
        if not _looks_like_real_secret(token):
            return match.group(0)
        total_hits += 1
        return f"{match.group(1)}[REDACTED]"

    text = _SOURCE_BEARER_RE.sub(_sub_bearer, text)

    def _sub_url_user(match: re.Match[str]) -> str:
        nonlocal total_hits
        userinfo = match.group(2)
        _, sep, password = userinfo.partition(":")
        if sep and password and not _looks_like_placeholder(password) and password not in {"pass", "password", "***"}:
            total_hits += 1
            return f"{match.group(1)}[REDACTED]@"
        return match.group(0)

    text = _URL_USER_RE.sub(_sub_url_user, text)

    def _sub_url_query(match: re.Match[str]) -> str:
        nonlocal total_hits
        cleaned, hits = _redact_url_query(match.group(0), source_mode=True)
        total_hits += hits
        return cleaned

    text = _URL_WITH_QUERY_RE.sub(_sub_url_query, text)

    def _sub_secret_assign(match: re.Match[str]) -> str:
        nonlocal total_hits
        val = match.group(3)
        if not _looks_like_real_secret(val):
            return match.group(0)
        total_hits += 1
        return f"{match.group(1)}{match.group(2)}[REDACTED]{match.group(2)}"

    text = _SOURCE_SECRET_ASSIGN_RE.sub(_sub_secret_assign, text)

    def _sub_unquoted_secret(match: re.Match[str]) -> str:
        nonlocal total_hits
        val = match.group(2)
        if not _looks_like_real_secret(val):
            return match.group(0)
        total_hits += 1
        return f"{match.group(1)}[REDACTED]"

    text = _SOURCE_UNQUOTED_SECRET_RE.sub(_sub_unquoted_secret, text)
    return text, total_hits


def safe_text_tracked(
    value: str,
    limit: int | None = DEFAULT_TEXT_LIMIT,
    *,
    max_bytes: int | None = None,
    source_mode: bool = False,
    protocol_preserve: bool = False,
) -> tuple[str, bool]:
    """Redact secrets and truncate with explicit truncation tracking.

    Returns a tuple of (sanitized_string, was_truncated).
    Ensures multi-byte UTF-8 boundaries are preserved and appends TRUNCATION_MARKER
    when truncation occurs.
    """
    if protocol_preserve:
        text, _ = _redact_env_secrets(value.encode("utf-8", errors="replace").decode("utf-8"), min_len=8)
    elif source_mode:
        text, _ = redact_source_text(value)
    else:
        text = redact_text(value)
    char_cut = limit is not None and len(text) > limit

    raw_bytes = text.encode("utf-8")
    byte_cut = max_bytes is not None and len(raw_bytes) > max_bytes

    if not char_cut and not byte_cut:
        return text, False

    marker = TRUNCATION_MARKER
    marker_bytes = len(marker.encode("utf-8"))

    if char_cut and limit is not None:
        text = text[:limit]
        raw_bytes = text.encode("utf-8")

    if max_bytes is not None:
        target_bytes = max(0, max_bytes - marker_bytes)
        if len(raw_bytes) > target_bytes:
            raw_bytes = raw_bytes[:target_bytes]
            text = raw_bytes.decode("utf-8", errors="ignore")

    return text + marker, True


def safe_text(
    value: str,
    limit: int | None = DEFAULT_TEXT_LIMIT,
    *,
    max_bytes: int | None = None,
) -> str:
    """Convenience wrapper returning only the sanitized string."""
    sanitized, _ = safe_text_tracked(value, limit=limit, max_bytes=max_bytes)
    return sanitized


def safe_payload(
    payload: Any,
    limit: int | None = DEFAULT_TEXT_LIMIT,
    *,
    max_bytes: int | None = None,
    total_bytes: int | None = None,
    source_mode: bool = False,
) -> Any:
    """Enforce credential redaction and truncation tracking across arbitrary nested structures.

    Invariant: Whenever content is truncated, set diff_complete=False, complete=False,
    lossless=False, and evidence_complete=False. Populate truncated_fields with exact field paths.
    """
    if total_bytes is None:
        total_bytes = _payload_limit
    if total_bytes < 512:
        raise ValueError("total_bytes must be at least 512.")
    exempt = ("diff", "content", "patch", "log", "chunk", "base64", "data_uri") if limit == DEFAULT_TEXT_LIMIT else ()
    result, _, _ = _safe_payload_track(
        payload,
        "",
        limit=limit,
        max_bytes=max_bytes,
        seen=set(),
        depth=0,
        exempt_keys=exempt,
        source_mode=source_mode,
    )
    if isinstance(result, dict):
        cuts = list(result.get("truncated_fields", []))
        while len(json.dumps(result, ensure_ascii=True).encode()) > total_bytes:
            candidates = [(len(json.dumps(v, ensure_ascii=True)), k) for k, v in result.items()
                          if isinstance(v, (str, list, dict)) and (len(v) > 1 if isinstance(v, str) else bool(v)) and k != "truncated_fields"]
            if not candidates:
                return {"error": "Response metadata exceeds the byte limit.", "evidence_complete": False,
                        "truncated": True, "truncated_fields": ["<root>"]}
            _, key = max(candidates)
            value = result[key]
            if isinstance(value, str):
                value = value.removesuffix(TRUNCATION_MARKER)
                excess = len(json.dumps(result, ensure_ascii=True).encode()) - total_bytes
                encoded = len(json.dumps(value, ensure_ascii=True))
                keep = int(len(value) * (encoded - excess) / encoded * 0.97) if encoded > excess > 0 else len(value) // 2
                keep = min(max(keep, 0), len(value) - 1) if len(value) > 1 else 0
                result[key] = value[:keep] + TRUNCATION_MARKER if len(value) > 1 else ""
            elif isinstance(value, list):
                result[key] = value[:len(value)//2]
            else:
                result[key] = dict(list(value.items())[:len(value)//2])
            cuts.append(key)
            result["truncated"] = True
            result["truncated_fields"] = sorted(set(cuts))
            _mark_response_incomplete(result, cuts)
        if result.get("truncated") and isinstance(result.get("diff"), str):
            content = result["diff"].removesuffix(TRUNCATION_MARKER)
            if result["diff"].endswith(TRUNCATION_MARKER):
                content = content.rsplit("\n", 1)[0] if "\n" in content else ""
                result["diff"] = content + TRUNCATION_MARKER
            for count_key in ("returned_lines", "diff_returned_lines"):
                if isinstance(result.get(count_key), int):
                    result[count_key] = min(result[count_key], len(content.splitlines()))
        if result.get("truncated"):
            if isinstance(result.get("files"), dict) and isinstance(result.get("count"), int):
                result["count"] = len(result["files"])
            if "representation_sha256" in result:
                import hashlib
                lines = result.get("lines")
                if isinstance(lines, list) and all(isinstance(x, dict) and isinstance(x.get("text"), str) for x in lines):
                    rep = "\n".join(x["text"] for x in lines)
                    result["representation_sha256"] = hashlib.sha256(rep.encode("utf-8")).hexdigest()
                else:
                    result["representation_sha256"] = None
                result.setdefault(
                    "reconstruction_warning",
                    "Returned file view was truncated by the response byte limit and is not lossless.",
                )
    return result


def _mark_incomplete(value: Any) -> None:
    if isinstance(value, dict):
        for key in value:
            if key in {"complete", "lossless", "all_lossless"} or key.endswith("_complete"):
                value[key] = False
            else:
                _mark_incomplete(value[key])
    elif isinstance(value, list):
        for item in value:
            _mark_incomplete(item)


def _mark_response_incomplete(value: dict[str, Any], cuts: list[str]) -> None:
    if "structured_outcomes_complete" in value and all(path == "log" or path.startswith("log.") for path in cuts):
        value["log_complete"] = False
    else:
        _mark_incomplete(value)


def _safe_payload_track(
    value: Any,
    key_path: str,
    *,
    limit: int | None,
    max_bytes: int | None,
    seen: set[int],
    depth: int,
    exempt_keys: tuple[str, ...] = (),
    source_mode: bool = False,
    protocol_preserve: bool = False,
) -> tuple[Any, list[str], bool]:
    """Internal recursive payload sanitizer tracking key paths and truncation."""
    if depth > MAX_RECURSION_DEPTH:
        path = key_path if key_path else "<root>"
        return "[recursion limit exceeded]", [path], True

    if value is None or isinstance(value, (int, float, bool)):
        return value, [], False

    if id(value) in seen:
        path = key_path if key_path else "<root>"
        return "[circular reference]", [path], True

    if isinstance(value, str):
        sanitized, was_cut = safe_text_tracked(
            value, limit=limit, max_bytes=max_bytes,
            source_mode=source_mode, protocol_preserve=protocol_preserve,
        )
        paths = [key_path] if (was_cut and key_path) else ([] if not was_cut else ["<root>"])
        return sanitized, paths, was_cut

    if isinstance(value, (bytes, bytearray)):
        decoded = value.decode("utf-8", errors="replace")
        sanitized, was_cut = safe_text_tracked(
            decoded, limit=limit, max_bytes=max_bytes,
            source_mode=source_mode, protocol_preserve=protocol_preserve,
        )
        paths = [key_path] if (was_cut and key_path) else ([] if not was_cut else ["<root>"])
        return sanitized, paths, was_cut

    if isinstance(value, (set, frozenset)):
        try:
            items_list = sorted(value)
        except TypeError:
            items_list = list(value)
        return _safe_payload_track(
            items_list,
            key_path,
            limit=limit,
            max_bytes=max_bytes,
            seen=seen,
            depth=depth,
            source_mode=source_mode,
        )

    if isinstance(value, dict):
        seen.add(id(value))
        try:
            result_dict: dict[str, Any] = {}
            all_truncated: list[str] = []
            diff_was_cut = False
            evidence_incomplete = False

            for k, v in value.items():
                k_str = str(k)
                child_key, key_cut = safe_text_tracked(
                    k_str, limit=limit, max_bytes=max_bytes,
                    protocol_preserve=(k_str in _PROTOCOL_PRESERVE_KEYS),
                )
                base_key = child_key
                collision = 1
                while child_key in result_dict:
                    collision += 1
                    child_key = f"{base_key} [duplicate {collision}]"
                child_path = f"{key_path}.{child_key}" if key_path else child_key
                child_preserve = isinstance(v, str) and _is_valid_protocol_scalar(k_str, v)
                child_val, child_cuts, child_incomplete = _safe_payload_track(
                    v,
                    child_path,
                    limit=None if (depth == 0 and k in exempt_keys) else limit,
                    max_bytes=max_bytes,
                    seen=seen,
                    depth=depth + 1,
                    source_mode=source_mode,
                    protocol_preserve=child_preserve,
                )
                if key_cut or collision > 1:
                    child_cuts.append(child_path)
                if k == "diff" and child_cuts and isinstance(child_val, str) and child_val.endswith(TRUNCATION_MARKER):
                    diff_was_cut = True
                    content = child_val[: -len(TRUNCATION_MARKER)]
                    last_nl = content.rfind("\n")
                    child_val = (content[:last_nl] if last_nl >= 0 else "") + TRUNCATION_MARKER

                result_dict[child_key] = child_val
                all_truncated.extend(child_cuts)
                evidence_incomplete = evidence_incomplete or child_incomplete

            if result_dict.get("truncated") is True:
                existing = result_dict.get("truncated_fields")
                fields = [p for p in existing if isinstance(p, str)] if isinstance(existing, list) else []
                all_truncated.extend(f"{key_path}.{p}" if key_path else p for p in fields)
                if not fields and not all_truncated:
                    all_truncated.append(key_path or "<root>")

            if all_truncated:
                if key_path != "files":
                    result_dict["truncated"] = True
                if key_path != "log" or "retained_complete" not in result_dict:
                    _mark_response_incomplete(result_dict, all_truncated)

                if diff_was_cut and "returned_lines" in result_dict and isinstance(result_dict["returned_lines"], int):
                    diff_val = result_dict.get("diff")
                    if isinstance(diff_val, str):
                        actual_lines = len(diff_val.removesuffix(TRUNCATION_MARKER).splitlines())
                        if actual_lines < result_dict["returned_lines"]:
                            result_dict["returned_lines"] = actual_lines

                if not key_path:
                    existing = result_dict.get("truncated_fields")
                    if isinstance(existing, list) and all(isinstance(p, str) for p in existing):
                        result_dict["truncated_fields"] = sorted(list(set(existing + all_truncated)))
                    else:
                        result_dict["truncated_fields"] = sorted(set(all_truncated))

            return result_dict, all_truncated, evidence_incomplete or bool(all_truncated)
        finally:
            seen.remove(id(value))

    if isinstance(value, (list, tuple)):
        seen.add(id(value))
        try:
            result_list: list[Any] = []
            all_truncated = []
            evidence_incomplete = False
            for idx, item in enumerate(value):
                child_path = f"{key_path}[{idx}]"
                child_val, child_cuts, child_incomplete = _safe_payload_track(
                    item,
                    child_path,
                    limit=limit,
                    max_bytes=max_bytes,
                    seen=seen,
                    depth=depth + 1,
                    source_mode=source_mode,
                    protocol_preserve=protocol_preserve,
                )
                result_list.append(child_val)
                all_truncated.extend(child_cuts)
                evidence_incomplete = evidence_incomplete or child_incomplete
            return result_list, all_truncated, evidence_incomplete
        finally:
            seen.remove(id(value))

    str_repr, was_cut = safe_text_tracked(repr(value), limit=limit, max_bytes=max_bytes)
    paths = [key_path] if (was_cut and key_path) else ([] if not was_cut else ["<root>"])
    return str_repr, paths, was_cut
