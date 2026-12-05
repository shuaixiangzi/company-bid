"""Personnel metadata shared by archive entry and candidate search."""

from datetime import date
import re
from typing import Literal


EmploymentStatus = Literal["active", "retired_rehire", "resigned", "unknown"]
DispatchStatus = Literal["available", "assigned", "restricted", "unknown"]
DispatchFilter = Literal["prefer_available", "available_only", "all"]
FilterMode = Literal["include_unknown", "strict"]

PERSONNEL_FIELDS = ("employment_status", "dispatch_status", "current_project", "available_after")
PERSONNEL_GAPS = (
    "在职/可派状态未维护，拟派前须经办核实",
    "退休返聘人员须按招标要求核验返聘协议、退休证及社保免缴说明",
)
_STATES = {"employment_status": EmploymentStatus.__args__, "dispatch_status": DispatchStatus.__args__}


def clean_personnel_field(key: str, value: object) -> str | None:
    if value is None or isinstance(value, str) and not value.strip():
        return None
    if not isinstance(value, str):
        raise ValueError(f"Invalid personnel value for {key}.")
    value = value.strip()
    if key in _STATES and value not in _STATES[key]:
        raise ValueError(f"Invalid personnel status for {key}.")
    if key == "current_project" and (len(value) > 200 or re.search(r"[\x00-\x1f\x7f]", value)):
        raise ValueError("Invalid current project.")
    if key == "available_after":
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError("Expected release date in YYYY-MM-DD format.")
        date.fromisoformat(value)
    return value


def personnel_fields(facts: list[dict], override: dict | None = None) -> dict:
    """Use a consistent maintained value across pages, with a bound review taking precedence."""
    result = {}
    for key in PERSONNEL_FIELDS:
        values = set()
        records = [override] if override is not None and key in override else facts
        for row in records:
            try:
                value = clean_personnel_field(key, row.get(key))
            except ValueError:
                continue
            if value is not None and (key not in _STATES or value != "unknown"):
                values.add(value)
        if key == "employment_status" and "resigned" in values:
            # Conflicting page metadata must never make a recorded departure dispatchable.
            result[key] = "resigned"
        else:
            result[key] = next(iter(values)) if len(values) == 1 else ("unknown" if key in _STATES else None)
    return result
