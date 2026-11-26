"""Purpose and frozen wire settings shared by the automatic and replay paths."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

from .contract_clause_packing import POLICY_KEY


DEFAULT_AUTOMATIC_CHAIN = "default_automatic_chain"
DIAGNOSTIC_REPLAY = "diagnostic_replay"
LEGACY_DIAGNOSTIC_REPLAY = "legacy_diagnostic_replay"
DIAGNOSTIC_PURPOSES = frozenset({DIAGNOSTIC_REPLAY, LEGACY_DIAGNOSTIC_REPLAY})

_LEGACY_SOURCE_KEYS = frozenset({
    "contract_heading_only_annex_source", "contract_attachment_citation_split_source",
    "contract_annex_intro_source", "contract_annex_list_source", "contract_annex_predecessor_source",
    "contract_annex_numbered_items_source", "contract_operative_line_source",
    "contract_performance_record_source", "native_reviewed_label_wrap_source", "failed_window_lineage",
    "illustrative_ocr_regions",
})


def historical_extraction_keys(config: dict) -> frozenset[str]:
    extraction = config.get("extraction")
    if not isinstance(extraction, dict):
        return frozenset()
    return frozenset(key for key in extraction if key in _LEGACY_SOURCE_KEYS or
                     key.endswith("_source_resolution") or key.startswith("failed_") and key.endswith("_replay"))


_window_inputs = ContextVar("legacy_window_inputs", default=None)


@contextmanager
def scoped_legacy_windows(regions, manifest, packing):
    token = _window_inputs.set((regions, manifest, packing))
    try:
        yield
    finally:
        _window_inputs.reset(token)


def legacy_window_scope() -> bool:
    return _window_inputs.get() is not None


def replay_window_inputs(config, manifest):
    scope = _window_inputs.get()
    if manifest is not None or scope is None:
        return config, manifest
    regions, authenticated_manifest, _ = scope
    config = replay_window_policy(config)
    return ({**config, "illustrative_ocr_regions": regions} if regions is not None else config), authenticated_manifest


def replay_window_policy(config):
    scope = _window_inputs.get()
    if scope is None or scope[2] is None:
        return config
    return {**config, POLICY_KEY: scope[2]}
