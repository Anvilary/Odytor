"""Deterministic documentation validator (standard library only; runs in sandbox or control plane).

Checks Markdown structural integrity without making network requests or claiming rendered output:
- Balanced fenced code blocks (``` and ~~~)
- Relative file links and local image/asset references (existence and non-escaping paths)
- Heading anchors (#slug and file.md#slug) using GitHub-compatible slug rules (with documented limitations)
- GitHub Markdown alerts ([!NOTE], [!TIP], [!IMPORTANT], [!WARNING], [!CAUTION])
- Balanced <details> / </details> and <summary> / </summary> collapsible sections
- Mermaid fenced block inventory (syntax validation requires an external Mermaid parser and is not assumed)
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

VALID_ALERTS = frozenset({"NOTE", "TIP", "IMPORTANT", "WARNING", "CAUTION"})
_FENCE_RE = re.compile(r"^(\s*)(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_ALERT_RE = re.compile(r"^\s*>\s*\[!([A-Za-z0-9_-]+)\]\s*(.*)$")
_LINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)]+)\)")
_TAG_RE = re.compile(r"</?(details|summary)\b[^>]*>", re.I)

DOCUMENTED_LIMITATIONS = [
    "Structural validation only: external HTTP(S) links are counted but not fetched (network-isolated).",
    "Heading anchor slugs approximate GitHub's github-slugger rules for ASCII/Unicode headings; complex inline HTML or nested Markdown formatting inside headings may differ slightly from rendered GitHub HTML.",
    "Mermaid blocks are inventoried and checked for fence closure, not rendered or parsed by a Mermaid JS engine.",
    "Rendered browser layout and visual appearance are not checked by docs-validate.",
]


def github_slug(heading_text: str) -> str:
    """Approximate GitHub heading anchor slugification (preserves snake_case underscores)."""
    # Strip inline code backticks and simple markdown links [text](url) -> text
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", heading_text)
    cleaned = cleaned.replace("`", "").replace("*", "")
    cleaned = cleaned.strip().lower()
    out = []
    for ch in cleaned:
        if ch.isalnum() or ch in {" ", "-", "_"}:
            out.append("-" if ch == " " else ch)
    return "".join(out)


def extract_headings(text: str) -> set[str]:
    """Return the set of GitHub-style heading anchors in a Markdown document."""
    slugs: set[str] = set()
    counts: dict[str, int] = {}
    in_fence: tuple[str, int] | None = None
    for line in text.splitlines():
        m = _FENCE_RE.match(line)
        if m:
            ch, length = m.group(2)[0], len(m.group(2))
            if in_fence is None:
                in_fence = (ch, length)
            elif in_fence[0] == ch and length >= in_fence[1] and not m.group(3).strip():
                in_fence = None
            continue
        if in_fence is not None:
            continue
        hm = _HEADING_RE.match(line)
        if hm:
            base = github_slug(hm.group(2))
            if not base:
                continue
            n = counts.get(base, 0)
            counts[base] = n + 1
            slugs.add(base if n == 0 else f"{base}-{n}")
    return slugs


def _clean_link_target(raw: str) -> str:
    target = raw.strip()
    if target.startswith("<") and ">" in target:
        return target[1:target.index(">")].strip()
    # Split optional title: (path "title")
    parts = target.split(None, 1)
    return parts[0] if parts else ""


def validate_markdown_tree(root: Path, selectors: tuple[str, ...] = (), *, max_files: int = 500) -> dict[str, Any]:
    """Validate Markdown files under `root` (optionally limited to `selectors`)."""
    root_resolved = root.resolve()
    md_files: list[Path] = []

    if selectors:
        for sel in selectors:
            candidate = (root_resolved / sel).resolve()
            if candidate != root_resolved and root_resolved not in candidate.parents:
                continue
            if candidate.is_file() and candidate.suffix.lower() in {".md", ".markdown"}:
                md_files.append(candidate)
            elif candidate.is_dir():
                for p in sorted(candidate.rglob("*.md")):
                    if ".git" not in p.parts:
                        md_files.append(p)
    else:
        for p in sorted(root_resolved.rglob("*.md")):
            if ".git" not in p.parts and "node_modules" not in p.parts and ".venv" not in p.parts:
                md_files.append(p)

    # Deduplicate while preserving order
    seen: set[Path] = set()
    unique_files: list[Path] = []
    for f in md_files:
        if f not in seen:
            seen.add(f)
            unique_files.append(f)
    truncated_files = len(unique_files) > max_files
    unique_files = unique_files[:max_files]

    heading_cache: dict[Path, set[str]] = {}

    def get_headings(path: Path) -> set[str]:
        if path not in heading_cache:
            try:
                heading_cache[path] = extract_headings(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                heading_cache[path] = set()
        return heading_cache[path]

    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    external_links = 0
    mermaid_blocks = 0
    alerts_checked = 0

    for md_path in unique_files:
        rel = md_path.relative_to(root_resolved).as_posix()
        try:
            text = md_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append({"file": rel, "line": 1, "code": "unreadable_file", "message": f"Cannot read UTF-8 Markdown: {exc}"})
            continue

        lines = text.splitlines()
        in_fence: tuple[str, int, int] | None = None
        details_stack: list[int] = []
        summary_stack: list[int] = []
        file_headings = get_headings(md_path)

        for lineno, line in enumerate(lines, 1):
            fm = _FENCE_RE.match(line)
            if fm:
                ch, length, info = fm.group(2)[0], len(fm.group(2)), fm.group(3).strip()
                if in_fence is None:
                    in_fence = (ch, length, lineno)
                    if info.split(None, 1)[0].lower() == "mermaid" if info else False:
                        mermaid_blocks += 1
                elif in_fence[0] == ch and length >= in_fence[1] and not info:
                    in_fence = None
                continue
            if in_fence is not None:
                continue

            # GitHub Markdown alerts
            am = _ALERT_RE.match(line)
            if am:
                alert_kind = am.group(1)
                alerts_checked += 1
                if alert_kind.upper() not in VALID_ALERTS or alert_kind != alert_kind.upper():
                    errors.append({
                        "file": rel, "line": lineno, "code": "invalid_github_alert",
                        "message": f"Unknown or non-uppercase GitHub alert '[!{alert_kind}]'; valid alerts: {', '.join(sorted(VALID_ALERTS))}.",
                    })
                elif am.group(2).strip():
                    warnings.append({
                        "file": rel, "line": lineno, "code": "alert_inline_text",
                        "message": f"GitHub alert '[!{alert_kind}]' should have its body on subsequent '>' lines.",
                    })

            # Collapsible <details> / <summary> balance (ignore inline code spans)
            no_inline_code = re.sub(r"`[^`]*`", "", line)
            for tag_match in _TAG_RE.finditer(no_inline_code):
                full_tag = tag_match.group(0).lower()
                tag_name = tag_match.group(1).lower()
                is_close = full_tag.startswith("</")
                stack = details_stack if tag_name == "details" else summary_stack
                if is_close:
                    if not stack:
                        errors.append({
                            "file": rel, "line": lineno, "code": f"unmatched_close_{tag_name}",
                            "message": f"Closing </{tag_name}> without matching opening <{tag_name}>.",
                        })
                    else:
                        stack.pop()
                else:
                    if tag_name == "summary" and not details_stack:
                        warnings.append({
                            "file": rel, "line": lineno, "code": "summary_outside_details",
                            "message": "<summary> appears outside an open <details> block.",
                        })
                    stack.append(lineno)

            # Links and local image/asset references
            for lm in _LINK_RE.finditer(no_inline_code):
                is_image = lm.group(1) == "!"
                raw_target = _clean_link_target(lm.group(3))
                if not raw_target:
                    errors.append({
                        "file": rel, "line": lineno, "code": "empty_link_target",
                        "message": "Markdown link or image has an empty target.",
                    })
                    continue
                parsed = urlsplit(raw_target)
                if parsed.scheme in {"http", "https"}:
                    external_links += 1
                    continue
                if parsed.scheme in {"mailto", "tel", "data"}:
                    continue
                if parsed.scheme:
                    warnings.append({
                        "file": rel, "line": lineno, "code": "non_http_scheme",
                        "message": f"Unusual link scheme '{parsed.scheme}:' in '{raw_target[:120]}'.",
                    })
                    continue

                # Anchor-only link within same file
                if raw_target.startswith("#"):
                    anchor = unquote(raw_target[1:]).lower()
                    if anchor and anchor not in file_headings:
                        errors.append({
                            "file": rel, "line": lineno, "code": "broken_anchor",
                            "message": f"Heading anchor '#{anchor}' not found in {rel}.",
                        })
                    continue

                # Relative path (optional #fragment)
                path_part = unquote(parsed.path)
                fragment = unquote(parsed.fragment).lower() if parsed.fragment else ""
                if path_part.startswith("/"):
                    target_path = (root_resolved / path_part.lstrip("/")).resolve()
                else:
                    target_path = (md_path.parent / path_part).resolve()
                if target_path != root_resolved and root_resolved not in target_path.parents:
                    errors.append({
                        "file": rel, "line": lineno, "code": "link_escapes_repo",
                        "message": f"Relative {'asset' if is_image else 'link'} escapes repository root: '{raw_target[:120]}'.",
                    })
                    continue
                if not target_path.exists():
                    errors.append({
                        "file": rel, "line": lineno, "code": "missing_local_asset" if is_image else "broken_relative_link",
                        "message": f"Missing local {'asset' if is_image else 'target'}: '{raw_target[:120]}'.",
                    })
                    continue
                if fragment and target_path.is_file() and target_path.suffix.lower() in {".md", ".markdown"}:
                    target_headings = get_headings(target_path)
                    if fragment not in target_headings:
                        errors.append({
                            "file": rel, "line": lineno, "code": "broken_cross_file_anchor",
                            "message": f"Heading anchor '#{fragment}' not found in '{path_part}'.",
                        })

        if in_fence is not None:
            errors.append({
                "file": rel, "line": in_fence[2], "code": "unclosed_code_fence",
                "message": f"Unclosed fenced code block opened at line {in_fence[2]}.",
            })
        for open_line in details_stack:
            errors.append({
                "file": rel, "line": open_line, "code": "unclosed_details",
                "message": f"Unclosed <details> opened at line {open_line}.",
            })
        for open_line in summary_stack:
            errors.append({
                "file": rel, "line": open_line, "code": "unclosed_summary",
                "message": f"Unclosed <summary> opened at line {open_line}.",
            })

    return {
        "files_checked": len(unique_files),
        "files_truncated": truncated_files,
        "errors_count": len(errors),
        "warnings_count": len(warnings),
        "errors": errors[:100],
        "warnings": warnings[:100],
        "external_links_count": external_links,
        "external_links_verified": False,
        "mermaid_blocks_count": mermaid_blocks,
        "mermaid_syntax_verified": False,
        "alerts_checked": alerts_checked,
        "limitations": list(DOCUMENTED_LIMITATIONS),
    }


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    root = Path(args[0]) if args else Path.cwd()
    selectors = tuple(args[1:])
    result = validate_markdown_tree(root, selectors)
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["files_checked"] > 0 and result["errors_count"] == 0 else (2 if result["files_checked"] == 0 else 1)


if __name__ == "__main__":
    sys.exit(main())
