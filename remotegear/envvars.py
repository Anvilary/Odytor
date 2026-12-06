"""Configuration names: REMOTEGEAR_* is canonical; ODYTOR_* and GIT_PLUS_* are temporary fallbacks.

All three spellings of a setting are accepted. When multiple spellings are present with different values the
setting is ambiguous and startup fails closed (nothing is guessed, in particular nothing less restrictive is
silently chosen). Standard library only, because the runner imports it too. Legacy fallbacks are retained in
0.1.0 for existing deployments and have a documented retirement policy.
"""
from __future__ import annotations

import os
from collections.abc import Mapping

NEW_PREFIX = "REMOTEGEAR_"
LEGACY_PREFIXES = ("ODYTOR_", "GIT_PLUS_")
LEGACY_PREFIX = LEGACY_PREFIXES[0]
ALL_PREFIXES = (NEW_PREFIX, *LEGACY_PREFIXES)


class EnvConflictError(ValueError):
    """The same setting is configured under multiple prefixes with different values."""


def lookup(suffix: str, environ: Mapping[str, str] | None = None) -> str | None:
    """Value of REMOTEGEAR_<suffix>, falling back to ODYTOR_<suffix> and GIT_PLUS_<suffix>; None when unset."""
    env = os.environ if environ is None else environ
    present: list[tuple[str, str]] = []
    for prefix in ALL_PREFIXES:
        key = prefix + suffix
        if key in env:
            present.append((key, env[key]))
    if not present:
        return None
    first_key, first_val = present[0]
    for other_key, other_val in present[1:]:
        if other_val != first_val:
            legacy_keys = [k for k, _ in present if not k.startswith(NEW_PREFIX)]
            remove_hint = ", ".join(legacy_keys) if legacy_keys else other_key
            raise EnvConflictError(
                f"{first_key} and {other_key} are both set with different values; "
                f"keep {NEW_PREFIX}{suffix} and remove {remove_hint}."
            )
    return first_val


def with_prefix(environ: Mapping[str, str], prefix_suffix: str) -> dict[str, str]:
    """Every setting whose suffix starts with prefix_suffix, keyed by its canonical REMOTEGEAR_ name (conflicts raise)."""
    found: dict[str, str] = {}
    for name in environ:
        for prefix in ALL_PREFIXES:
            if name.startswith(prefix + prefix_suffix):
                suffix = name[len(prefix):]
                found.setdefault(NEW_PREFIX + suffix, lookup(suffix, environ))  # type: ignore[arg-type]
    return found


def legacy_names_in_use(environ: Mapping[str, str] | None = None) -> list[str]:
    """ODYTOR_* and GIT_PLUS_* names that are set (and not shadowed by an identical REMOTEGEAR_ twin)."""
    env = os.environ if environ is None else environ
    found: list[str] = []
    for name in env:
        for prefix in LEGACY_PREFIXES:
            if name.startswith(prefix):
                suffix = name[len(prefix):]
                if NEW_PREFIX + suffix not in env:
                    found.append(name)
                break
    return sorted(found)


def default_state_dir(state: str, new: str, legacy: str | tuple[str, ...], leaf: str = "") -> str:
    """<state>/<new>[/<leaf>], unless an installation made under an older name already holds data there."""
    fresh = os.path.join(state, new, leaf) if leaf else os.path.join(state, new)
    if os.path.isdir(fresh):
        return fresh
    legacy_names = (legacy,) if isinstance(legacy, str) else tuple(legacy)
    for name in legacy_names:
        old = os.path.join(state, name, leaf) if leaf else os.path.join(state, name)
        if os.path.isdir(old):
            return old
    return fresh
