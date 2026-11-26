"""Archived single-tender N2 compatibility checks. Loaded only by explicit replay."""
from __future__ import annotations

from .chain_purpose import DIAGNOSTIC_PURPOSES


def validate_legacy_extraction(config, failure):
    from .contract_heading_only_annex import SOURCE_CONFIG_KEY as HEADING_ONLY_ANNEX_CONFIG_KEY
    from .extraction_failed_scoring_replay import (
        FAILED_CONTRACT_HEADING_ONLY_ANNEX_REPLAY, FAILED_CONTRACT_OPTIONAL_FIELDS_REPLAY, FAILED_NUMBERED_CONTRACT_CLAUSE_REPLAY,
    )
    from .extraction_window_lineage import CONFIG_KEY as FAILED_WINDOW_LINEAGE, lineage_extraction_keys

    extraction = config.get("extraction")
    provider = config.get("structured_provider", config.get("provider"))
    diagnostic = (config.get("pipeline") == "automatic" and config.get("run_purpose") in DIAGNOSTIC_PURPOSES
                  and isinstance(provider, dict) and provider.get("mode") == "diagnostic_mixed")
    scoring_keys = {"price_scoring_source_resolution", "failed_scoring_replay"}
    row_keys = {"scoring_row_source_resolution", "failed_scoring_rows_replay"}
    cover_keys = {"response_cover_source_resolution", "failed_response_cover_replay"}
    review_keys = {"response_review_table_source_resolution", "failed_response_review_table_replay"}
    letter_keys = {"response_letter_source_resolution", "failed_response_letter_replay"}
    reflow_keys = {"response_cell_reflow_source_resolution", "failed_response_cell_reflow_replay"}
    illustration_keys = {"illustration_source_resolution", "failed_illustration_replay"}
    annex_keys = {"contract_annex_source_resolution", "failed_contract_annex_replay"}
    interested_parties_keys = {"contract_interested_parties_source_resolution", "failed_contract_interested_parties_replay"}
    insurance_acceptance_keys = {"contract_insurance_acceptance_source_resolution",
                                 "failed_contract_insurance_acceptance_replay"}
    heading_only_annex_keys = {HEADING_ONLY_ANNEX_CONFIG_KEY, FAILED_CONTRACT_HEADING_ONLY_ANNEX_REPLAY}
    if isinstance(extraction, dict) and lineage_extraction_keys().intersection(extraction):
        if not (heading_only_annex_keys | {FAILED_WINDOW_LINEAGE}).issubset(extraction):
            raise failure("FAILED_WINDOW_LINEAGE_CONFIG_INVALID")
    if isinstance(extraction, dict) and heading_only_annex_keys.intersection(extraction):
        if not (heading_only_annex_keys | {FAILED_CONTRACT_OPTIONAL_FIELDS_REPLAY}).issubset(extraction):
            raise failure("FAILED_CONTRACT_HEADING_ONLY_ANNEX_CONFIG_INVALID")
    if isinstance(extraction, dict) and FAILED_CONTRACT_OPTIONAL_FIELDS_REPLAY in extraction:
        if FAILED_NUMBERED_CONTRACT_CLAUSE_REPLAY not in extraction:
            raise failure("FAILED_CONTRACT_OPTIONAL_FIELDS_CONFIG_INVALID")
    if isinstance(extraction, dict) and FAILED_NUMBERED_CONTRACT_CLAUSE_REPLAY in extraction:
        if not insurance_acceptance_keys.issubset(extraction):
            raise failure("FAILED_NUMBERED_CONTRACT_CLAUSE_CONFIG_INVALID")
    if isinstance(extraction, dict) and insurance_acceptance_keys.intersection(extraction):
        if not (insurance_acceptance_keys | interested_parties_keys).issubset(extraction):
            raise failure("FAILED_CONTRACT_INSURANCE_ACCEPTANCE_CONFIG_INVALID")
    if isinstance(extraction, dict) and interested_parties_keys.intersection(extraction):
        if not (interested_parties_keys | annex_keys).issubset(extraction):
            raise failure("FAILED_CONTRACT_INTERESTED_PARTIES_CONFIG_INVALID")
    if isinstance(extraction, dict) and annex_keys.intersection(extraction):
        if not (annex_keys | illustration_keys).issubset(extraction):
            raise failure("FAILED_CONTRACT_ANNEX_CONFIG_INVALID")
    if isinstance(extraction, dict) and illustration_keys.intersection(extraction):
        if not (illustration_keys | reflow_keys).issubset(extraction):
            raise failure("FAILED_ILLUSTRATION_CONFIG_INVALID")
    if isinstance(extraction, dict) and reflow_keys.intersection(extraction):
        if not (reflow_keys | letter_keys).issubset(extraction):
            raise failure("FAILED_RESPONSE_CELL_REFLOW_CONFIG_INVALID")
    if isinstance(extraction, dict) and letter_keys.intersection(extraction):
        if not (letter_keys | review_keys).issubset(extraction):
            raise failure("FAILED_RESPONSE_LETTER_CONFIG_INVALID")
    if isinstance(extraction, dict) and review_keys.intersection(extraction):
        if not (review_keys | cover_keys).issubset(extraction):
            raise failure("FAILED_RESPONSE_REVIEW_TABLE_CONFIG_INVALID")
    if isinstance(extraction, dict) and cover_keys.intersection(extraction):
        if not (cover_keys | row_keys).issubset(extraction):
            raise failure("FAILED_RESPONSE_COVER_CONFIG_INVALID")
    if isinstance(extraction, dict) and row_keys.intersection(extraction):
        if not (row_keys | scoring_keys).issubset(extraction):
            raise failure("FAILED_SCORING_ROWS_CONFIG_INVALID")
    if isinstance(extraction, dict) and scoring_keys.intersection(extraction):
        if not scoring_keys.issubset(extraction) or "failed_cell_wrap_replay" not in extraction:
            raise failure("FAILED_SCORING_CONFIG_INVALID")
    if not diagnostic:
        if isinstance(extraction, dict) and "failed_cell_wrap_replay" in extraction:
            raise failure("FAILED_SCORING_REPLAY_MODE_REQUIRED" if "failed_scoring_replay" in extraction
                                  else "FAILED_CELL_WRAP_REPLAY_MODE_REQUIRED")
        raise failure("LEGACY_EXTRACTION_REPLAY_MODE_REQUIRED")
