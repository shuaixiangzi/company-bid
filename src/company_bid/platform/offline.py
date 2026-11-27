"""Deterministic wire transports for offline platform acceptance runs."""

from __future__ import annotations

from hashlib import sha256
import json
import re

from ..material_deepseek_ocr import MaterialDeepSeekOCRFailure
from ..provider import ProviderFailure
from ..storage import digest, json_bytes


OFFLINE_TRANSPORT_VERSION = "platform-offline-v1"
_HASH = re.compile(r"[0-9a-f]{64}")
_FORMAT_TITLE = re.compile(r"(?:[一二三四五六七八九十\d]+[、.．]\s*)?(?:报价明细表|分项报价表|报价一览表)")
_REQUIRED = re.compile(r"应|须|必须|不得|提供|签字|签署|提交|递交")
_TECHNICAL = re.compile(r"技术方案|实施方案|现场安全管理|服务方案|质量保障")
_LICENSE = re.compile(r"营业执照|许可证|资质证书|认证证书")
_PERSONNEL = re.compile(r"项目负责人|项目经理|技术负责人|社保|人员")
_SIGNING = re.compile(r"法定代表人|签字|签章|授权委托")
_DELIVERY = re.compile(r"递交|投递|邮寄|密封|开标")


def validate_recordings(value: dict) -> dict:
    if not isinstance(value, dict) or len(value) > 1000:
        raise ValueError("Invalid offline OCR recordings.")
    for source_sha, entries in value.items():
        if (not isinstance(source_sha, str) or not _HASH.fullmatch(source_sha)
                or not isinstance(entries, dict) or len(entries) > 1000):
            raise ValueError("Invalid offline OCR recording source.")
        for locator, entry in entries.items():
            if not isinstance(locator, str) or not locator or len(locator) > 1000 or not isinstance(entry, dict):
                raise ValueError("Invalid offline OCR recording location.")
            image_hash = entry.get("image_sha256")
            body = set(entry) - {"image_sha256"}
            if image_hash is not None and (not isinstance(image_hash, str) or not _HASH.fullmatch(image_hash)):
                raise ValueError("Invalid offline OCR recording image hash.")
            if body == {"text"} and isinstance(entry["text"], str) and 0 < len(entry["text"]) <= 40_000:
                continue
            if body != {"error"} or entry["error"] is not True:
                raise ValueError("Invalid offline OCR recording response.")
    return value


def ocr_transport(recordings, body, media, secret, timeout, *, identity, image, width, height, purpose):
    locator = identity.get("locator", str(identity.get("target", "")))
    entry = recordings.get(identity["source_sha256"], {}).get(locator)
    image_hash = sha256(image).hexdigest()
    if entry is None:
        raise MaterialDeepSeekOCRFailure("MATERIAL_OCR_OFFLINE_RECORDING_MISSING")
    if image_hash != identity["image_sha256"] or entry.get("image_sha256", image_hash) != image_hash:
        raise MaterialDeepSeekOCRFailure("MATERIAL_OCR_OFFLINE_IMAGE_MISMATCH")
    if entry.get("error"):
        raise MaterialDeepSeekOCRFailure("MATERIAL_OCR_OFFLINE_RECORDED_FAILURE")
    # The existing quality validator consumes the official rich-layout wire form.
    text = "<｜ref｜>text<｜/ref｜><｜box｜>[[30, 40, 970, 960]]<｜/box｜>\n" + entry["text"]
    return 200, {}, json_bytes({"id": "ocr-offline-" + digest(identity)[:24], "object": "ocr.result",
        "created": 0, "purpose": purpose, "page_count": 1,
        "pages": [{"index": 0, "text": text, "finish_reason": "stop"}],
        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}})


def _classification(text):
    if not _REQUIRED.search(text):
        return None
    if _TECHNICAL.search(text):
        return {"category": "technical", "response_mode": "writing"}
    if license_match := _LICENSE.search(text):
        return {"category": "qualification", "response_mode": "attachment",
                "attachment_keywords": [license_match[0]]}
    if _PERSONNEL.search(text):
        return {"category": "qualification", "response_mode": "factual_response"}
    if _SIGNING.search(text) or _DELIVERY.search(text):
        return {"category": "procedure", "response_mode": "procedure"}
    if "报价" in text:
        return {"category": "commercial", "response_mode": "factual_response"}
    return None


def _extraction(request):
    window = request["window"]
    blocks = window["blocks"]
    requirements, chapters = [], []
    for index, block in enumerate(blocks):
        if block["kind"] != "paragraph" or block.get("read_disposition") or block.get("illustration_source_use"):
            continue
        text = block["text"].strip()
        citation = {"block_ids": [block["block_id"]]}
        following = blocks[index + 1:index + 2]
        if _FORMAT_TITLE.fullmatch(text) and following and following[0]["kind"] == "table":
            requirements.append({"citation": citation, "category": "fixed_table", "response_mode": "table",
                                 "format_status": "prescribed", "format_title": text})
            chapters.append({"title": text, "level": 1, "citation": citation,
                             "content_block_ids": [block["block_id"], following[0]["block_id"]],
                             "requirement_indices": [len(requirements) - 1]})
        elif classified := _classification(text):
            requirements.append({"citation": citation, "format_status": "not_prescribed", **classified})
    return {"window_id": window["window_id"], "processing_declaration": "processed_not_semantically_accepted",
            "unresolved_block_ids": [], "requirements": requirements, "format_chapters": chapters,
            "format_status": "specified" if chapters else "none_verified"}


def _risk_items(source_rows):
    items = []
    for block_id, _, _, row, column, text in source_rows:
        if _classification(text) is None:
            continue
        if _SIGNING.search(text):
            kind = "signing_or_authorization"
        elif _PERSONNEL.search(text):
            kind = "personnel_or_social_security"
        elif _LICENSE.search(text):
            kind = "mandatory_certificate_or_screenshot"
        else:
            continue
        items.append({"risk_type": kind, "summary": text.strip()[:60], "source_block_ids": [block_id],
                      "source_spans": [{"block_id": block_id, "row": row, "column": column, "quote": text}],
                      "key_constraints": [text]})
    return {"items": items}


def _model_candidate(request):
    task = request.get("task_type")
    if task == "extract_requirements":
        return _extraction(request)
    if task == "build_document_map":
        return {"schema_version": "document-map-v1", "document_zones": [], "format_sections": [],
                "toc_entries": [], "table_note_bindings": [], "illustration_blocks": []}
    if task == "resolve_format_ambiguity":
        return {"decisions": [{"finding_id": row["finding_id"], "action": "unresolved_needs_human",
                               "target_ids": [], "evidence_block_ids": [], "confidence": "low",
                               "rationale": "来源需人工核对"} for row in request["questions"]]}
    if task == "extract_high_risk_checklist":
        return _risk_items(request["sources"])
    if task == "verify_high_risk_equivalence":
        return {"claims": [{"audit_item_id": row["audit_item_id"], "requirement_id": None,
                            "confidence": "low", "rationale": "保留人工核对"} for row in request["items"]]}
    if task == "map_form_fields":
        return {"grid_sha256": request["grid_sha256"], "fills": []}
    if task == "material_candidate_recall":
        return {"query_id": request["query_id"], "catalog_sha256": request["catalog_sha256"],
                "candidates": [], "unresolved_conditions": []}
    if task is None and "section" in request and "requirements" in request:
        count = request.get("coverage_contract", {}).get("must_cover_count", 0)
        return {"paragraphs": ["拟依据招标技术要求制定实施安排。作业前核对任务范围、现场条件和安全措施，"
                               "按流程留存实施与复核记录。"], "steps": [],
                "coverage": [{"item_index": index, "paragraph_indices": [0], "step_indices": []}
                             for index in range(count)]}
    raise ProviderFailure("OFFLINE_MODEL_TASK_UNSUPPORTED")


def model_transport(endpoint, payload, secret, timeout, **kwargs):
    request = json.loads(payload["messages"][1]["content"])
    candidate = _model_candidate(request)
    return {"id": "offline-" + digest(request)[:24],
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(candidate, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
