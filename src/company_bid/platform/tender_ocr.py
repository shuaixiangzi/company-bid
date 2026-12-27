"""Read required scan pages through the platform's official OCR call ledger."""

from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from decimal import Decimal
from hashlib import file_digest, sha256
from io import BytesIO
import json
import math
from pathlib import Path
import re
from threading import Lock
from time import sleep
import unicodedata

import pypdfium2 as pdfium
from PIL import Image
from pypdfium2.raw import FPDF_PAGEOBJ_IMAGE

from .. import material_deepseek_ocr as official
from ..material_ocr_quality import (MATERIAL_OCR_QUALITY_VERSION, OCR_TABLE_TRAILING_CELLS_PADDED, MaterialOCRQualityFailure,
                                    SEMI_FINISHED_TENDER_LAYOUT_POLICY_V2, SEMI_FINISHED_TENDER_LAYOUT_POLICY_V3,
                                    SEMI_FINISHED_TENDER_LAYOUT_POLICY_V4, SEMI_FINISHED_TENDER_LAYOUT_POLICY_V5)
from ..ocr import renderer_version
from ..provider import ProviderFailure
from ..runtime import ProviderBudgetLedgerError, call_budget_summary
from ..storage import RunLockedError, StorageError, atomic_json, digest, process_lock
from .quotas import RunBudget, RunBudgetExceeded


OCR_CAP = Decimal("0.75")
PAGE_RESERVE = Decimal("0.0015")
MAX_PAID_PAGES = int(OCR_CAP / PAGE_RESERVE)
# Frozen adapter descriptor values kept immutable so historical OCR cache &
# policy serialization hashes remain valid; live admission uses OCR_CAP / MAX_PAID_PAGES in _admit().
_FROZEN_ADAPTER_MAX_CALLS = 66
_FROZEN_ADAPTER_MAX_USD = "0.10"
TEXT_UNREADABLE = "SEMI_FINISHED_TENDER_OCR_TEXT_UNREADABLE"
RICH_PURPOSE = "rich_layout_recognition"
TEXT_PURPOSE = "text_recognition"
_SOURCE = "deepseek_official_ocr"
_OPERATION = "semi_finished_tender_ocr"
_SCHEMA = "bid.tender-ocr-cache.v1"
_INTENT = "bid.tender-ocr-intent.v1"
_READING_VERSION = "semi-finished-tender-ocr.v1"
_ID = re.compile(r"[0-9a-f]{32}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_PAGE_NUMBER = re.compile(r"[\d\s第页/—\-]+\Z")
_WINDOWS_SYMBOL = re.compile(r"[\uf020-\uf0ff]")
_SYMBOL_PLACEHOLDER = "□[符号待核原图]"
_UNREADABLE = re.compile(r"[\[【（(](?:无法识别|不可辨认|模糊不清|unreadable|illegible)[\]】）)]|<\?>", re.I)
_PDF_LOCK = Lock()  # PDFium is not safe to enter concurrently, including for distinct PDFs.
_LAYOUT_BY_VERSION = {2: SEMI_FINISHED_TENDER_LAYOUT_POLICY_V2, 3: SEMI_FINISHED_TENDER_LAYOUT_POLICY_V3,
                      4: SEMI_FINISHED_TENDER_LAYOUT_POLICY_V4, 5: SEMI_FINISHED_TENDER_LAYOUT_POLICY_V5}
_LATEST_LAYOUT_VERSION = max(_LAYOUT_BY_VERSION)


def ocr_configuration(*, legacy=False, purpose="rich_layout_recognition", version=None) -> dict:
    if version is None:
        version = 1 if legacy else _LATEST_LAYOUT_VERSION
    if type(version) is not int or version not in {1, *_LAYOUT_BY_VERSION} or (legacy and version != 1):
        raise ValueError("Unknown tender OCR policy version.")
    adapter = {"engine": "deepseek_ocr", "purpose": purpose, "max_attempts": 1,
               "timeout_seconds": 90, "max_run_calls": _FROZEN_ADAPTER_MAX_CALLS, "max_run_usd": _FROZEN_ADAPTER_MAX_USD,
               "reserve_usd_per_page": str(PAGE_RESERVE)}
    adapter["expected_engine_fingerprint"] = official.engine_fingerprint(adapter)
    identity = {
        "adapter": adapter["expected_engine_fingerprint"], "reading_version": _READING_VERSION,
        "quality_version": MATERIAL_OCR_QUALITY_VERSION, "renderer": renderer_version(), "dpi": 200,
    }
    if version != 1 and purpose == "rich_layout_recognition":
        identity["layout_policy"] = _LAYOUT_BY_VERSION[version]
    return {"adapter": adapter, "engine_fingerprint_sha256": digest(identity)}


def ocr_config_version(config):
    purpose = config["adapter"]["purpose"]
    for version in range(_LATEST_LAYOUT_VERSION, 0, -1):
        if config == ocr_configuration(version=version, purpose=purpose):
            return version
    raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_CONFIGURATION_CHANGED")


def parse_ocr_response(payload, *, config, **kwargs):
    version = ocr_config_version(config)
    if config["adapter"]["purpose"] == "rich_layout_recognition":
        if version == 1:
            return official.parse_response(payload, options=config["adapter"], **kwargs)
        return official.parse_response(payload, options=config["adapter"], operation=_OPERATION,
                                       layout_policy=_LAYOUT_BY_VERSION[version], **kwargs)
    return official.parse_response(payload, options=config["adapter"], operation=_OPERATION, **kwargs)


def _usable_text(text: str) -> bool:
    return (bool(text) and "\ufffd" not in text and any(c.isalnum() for c in text)
            and all(unicodedata.category(c) not in {"Cs", "Co", "Cn"} for c in text))


def _usable_native(text: str) -> bool:
    return _usable_text(text) and _PAGE_NUMBER.fullmatch(text) is None


def _native_symbols(text: str) -> tuple[str, int]:
    candidates = _WINDOWS_SYMBOL.findall(text)
    if not candidates:
        return text, 0
    # A font-dependent code point cannot establish a checkbox state or an
    # operator. Keep the surrounding readable text and flag the glyph itself.
    readable = _WINDOWS_SYMBOL.sub("", text)
    count = len(candidates)
    if (count <= 16 and count * 50 <= sum(not c.isspace() for c in readable)
            and _usable_native(readable) and sum(c.isalnum() for c in readable) >= 24):
        return _WINDOWS_SYMBOL.sub(_SYMBOL_PLACEHOLDER, text), count
    return text, 0


PDF_READING_POLICY_LEGACY = "tender-pdf-reading.v1"
PDF_READING_POLICY_CURRENT = "tender-pdf-reading.v2"
_PDF_READING_POLICIES = frozenset({PDF_READING_POLICY_LEGACY, PDF_READING_POLICY_CURRENT})


def _classify_pdf_page(
    page, *, reading_version: str = PDF_READING_POLICY_CURRENT
) -> tuple[str, bool, int, bool]:
    if reading_version not in _PDF_READING_POLICIES:
        raise ProviderFailure("SEMI_FINISHED_TENDER_PDF_READING_POLICY_UNKNOWN")
    text_page = page.get_textpage()
    try:
        raw = text_page.get_text_bounded().strip()
    finally:
        text_page.close()
    text, symbol_count = _native_symbols(raw)
    usable_native = _usable_native(text)
    legacy = reading_version == PDF_READING_POLICY_LEGACY
    # Historical manifests froze the pre-scan-aware rule: any usable native text
    # without PUA symbols wins before image analysis. New reads keep substantial
    # or normalized-symbol native text and otherwise test the large-image rule.
    if legacy:
        if not symbol_count and usable_native:
            return text, False, 0, False
    elif usable_native and (symbol_count or sum(c.isalnum() for c in text) >= 24):
        return text, False, symbol_count, False
    width, height = page.get_size()
    if not all(math.isfinite(value) and value > 0 for value in (width, height)):
        raise ProviderFailure("SEMI_FINISHED_TENDER_PDF_INVALID")
    coverage = 0.0
    for image in page.get_objects(filter=[FPDF_PAGEOBJ_IMAGE]):
        left, bottom, right, top = image.get_bounds()
        coverage += max(0, min(width, right) - max(0, left)) * max(0, min(height, top) - max(0, bottom))
        if coverage >= 0.20 * width * height:
            return raw, True, 0, False
    if legacy:
        if symbol_count:
            return text, False, symbol_count, False
    else:
        if usable_native:
            return text, False, 0, False
        if symbol_count:
            return text, False, symbol_count, False
    # An empty extraction is not a blank page if PDFium found painted content.
    # For a bare page number, require that there be no non-text objects.
    if not text:
        blank = not any(page.get_objects())
    else:
        blank = _PAGE_NUMBER.fullmatch(text) is not None and not any(
            obj.type != pdfium.raw.FPDF_PAGEOBJ_TEXT for obj in page.get_objects())
    return text, False, 0, blank


def pdf_page_reading(page) -> tuple[str, bool]:
    """Return stripped native text and whether a large image must be transcribed."""
    text, image_only, _, _ = _classify_pdf_page(page, reading_version=PDF_READING_POLICY_LEGACY)
    return text, image_only


def render_png(page, *, rotate_cw=0) -> bytes:
    if type(rotate_cw) is not int or rotate_cw not in {0, 90, 180, 270}:
        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_ROTATION_INVALID")
    width, height = page.get_size()
    if not all(math.isfinite(value) and value > 0 for value in (width, height)):
        raise ProviderFailure("SEMI_FINISHED_TENDER_PDF_INVALID")
    scale = min(200 / 72, (official.MAX_IMAGE_DIMENSION - 1) / max(width, height),
                math.sqrt((official.MAX_IMAGE_PIXELS * 0.99) / (width * height)))
    for _ in range(6):
        bitmap = page.render(scale=scale, rev_byteorder=True)
        try:
            with ExitStack() as stack:
                image = stack.enter_context(bitmap.to_pil())
                if rotate_cw:
                    transpose = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
                                 270: Image.Transpose.ROTATE_90}[rotate_cw]
                    image = stack.enter_context(image.transpose(transpose))
                output = BytesIO()
                image.save(output, format="PNG")
        finally:
            bitmap.close()
        raw = output.getvalue()
        if len(raw) <= official.MAX_IMAGE_BYTES:
            return raw
        scale *= 0.82
    raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_IMAGE_LIMIT")


@dataclass(frozen=True)
class Page:
    number: int
    has_native_text: bool
    image_only: bool
    png: bytes | None
    native_text: str
    pua_symbol_count: int = 0
    blank: bool = False


@contextmanager
def pdf_pages(path, guard, *, render: bool | set[int], rotations: dict[int, int] | None = None,
              on_page=None, reading_version: str = PDF_READING_POLICY_CURRENT):
    """Hold PDFium's lock for local operations only, leaving it free during traffic."""
    if reading_version not in _PDF_READING_POLICIES:
        raise ProviderFailure("SEMI_FINISHED_TENDER_PDF_READING_POLICY_UNKNOWN")
    pdf = None
    try:
        try:
            with _PDF_LOCK:
                pdf = pdfium.PdfDocument(path)
                count = len(pdf)
        except (OSError, ValueError, pdfium.PdfiumError):
            raise ProviderFailure("SEMI_FINISHED_TENDER_PDF_INVALID") from None
        if rotations is None:
            rotations = {}
        if not isinstance(rotations, dict) or any(
                type(number) is not int or not 1 <= number <= count
                or type(angle) is not int or angle not in {0, 90, 180, 270}
                for number, angle in rotations.items()):
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_ROTATION_INVALID")

        def pages():
            for index in range(count):
                guard()
                number = index + 1
                if on_page is not None:
                    on_page(number)
                try:
                    with _PDF_LOCK:
                        page = pdf[index]
                        try:
                            text, image_only, symbol_count, blank = _classify_pdf_page(
                                page, reading_version=reading_version)
                            should_render = render is True or isinstance(render, set) and number in render
                            png = render_png(page, rotate_cw=rotations.get(number, 0)) if image_only and should_render else None
                        finally:
                            page.close()
                except (OSError, ValueError, pdfium.PdfiumError):
                    raise ProviderFailure("SEMI_FINISHED_TENDER_PDF_INVALID") from None
                native = _usable_native(text) and not image_only
                yield Page(number, native, image_only, png, text if native else "", symbol_count, blank)

        yield count, pages()
    finally:
        if pdf is not None:
            with _PDF_LOCK:
                pdf.close()


def is_plain_scan_placeholder(path, page_number, *, guard=lambda: None) -> bool:
    """Prove a page is only one text-free solid-colour bitmap plus a page number.

    Any ambiguity (extra objects, paths, other text, undecodable image) returns
    False so callers stop instead of assuming the unread page is inert.
    """
    if type(page_number) is not int or page_number < 1:
        return False
    guard()
    try:
        with _PDF_LOCK:
            pdf = pdfium.PdfDocument(path)
            try:
                if page_number > len(pdf):
                    return False
                page = pdf[page_number - 1]
                try:
                    guard()
                    text_page = page.get_textpage()
                    try:
                        raw = text_page.get_text_bounded().strip()
                    finally:
                        text_page.close()
                    if not raw or _PAGE_NUMBER.fullmatch(raw) is None:
                        return False
                    objects = list(page.get_objects())
                    images = [obj for obj in objects if obj.type == FPDF_PAGEOBJ_IMAGE]
                    if len(images) != 1 or any(
                            obj.type not in {FPDF_PAGEOBJ_IMAGE, pdfium.raw.FPDF_PAGEOBJ_TEXT}
                            for obj in objects):
                        return False
                    image = images[0]
                    width, height = image.get_px_size()
                    if not all(type(value) is int and value > 0 for value in (width, height)):
                        return False
                    if (width > official.MAX_IMAGE_DIMENSION or height > official.MAX_IMAGE_DIMENSION
                            or width * height > official.MAX_IMAGE_PIXELS):
                        return False
                    guard()
                    bitmap = image.get_bitmap(render=False)
                    try:
                        with bitmap.to_pil() as image:
                            rgba = image.convert("RGBA")
                            try:
                                return all(low == high for low, high in rgba.getextrema())
                            finally:
                                rgba.close()
                    finally:
                        bitmap.close()
                finally:
                    page.close()
            finally:
                pdf.close()
    except ProviderFailure:
        raise
    except (OSError, ValueError, pdfium.PdfiumError, AttributeError):
        return False


def _verify_source(row, store):
    path = Path(row["path"]).resolve()
    if not path.is_relative_to(store.root.resolve()):
        raise ProviderFailure("SEMI_FINISHED_SOURCE_OUTSIDE_STORE")
    try:
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() == row["sha256"]:
                return path
    except OSError:
        pass
    raise ProviderFailure("SEMI_FINISHED_SOURCE_INTEGRITY")


def ocr_source_title(row) -> str:
    title = re.split(r"[/\\]", row["title"])[-1]
    return "".join(c for c in title if not unicodedata.category(c).startswith("C")).strip()[:160]


def _key(row, page, config) -> dict:
    return {"source_sha256": row["sha256"], "page": page.number,
            "rendered_png_sha256": sha256(page.png).hexdigest(),
            "engine_fingerprint_sha256": config["engine_fingerprint_sha256"]}


def _cache_directory(store, source_sha, fingerprint, simulation):
    base = "tender-ocr-test-cache" if simulation else "tender-ocr-cache"
    identifier = digest([source_sha, fingerprint])[:32]
    return store.resolve(f"{base}/{identifier}")


def _paths(store, key, simulation) -> tuple[Path, Path, Path]:
    folder = _cache_directory(store, key["source_sha256"], key["engine_fingerprint_sha256"], simulation)
    identifier = digest(key)[:32]
    location = folder / f"p{key['page']}-{identifier}"
    return location.with_suffix(".json"), location.with_suffix(".intent"), location.with_suffix(".lock")


def _ocr_text(result) -> str:
    text = result["text"].strip()
    if not _usable_text(text) or _UNREADABLE.search(text):
        raise ProviderFailure(TEXT_UNREADABLE)
    return text


@dataclass(frozen=True)
class UnreadOCR:
    receipt: dict
    intent: dict


@dataclass(frozen=True)
class OCRFallback:
    rich: UnreadOCR
    text: tuple | UnreadOCR | None = None


class OCRPageText(str):
    """Authenticated page text with transient table shapes from the same response."""

    tables: list[dict]
    layout_findings: list[dict]

    def __new__(cls, text: str, tables=(), *, layout_findings=()):
        reading = super().__new__(cls, text)
        reading.layout_findings = list(layout_findings)
        reading.tables = []
        for number, table in enumerate(tables, 1):
            cells = table["cells"]
            reading.tables.append({
                "table": number,
                "row_count": table["row_count"],
                "column_count": table["column_count"],
                "blank_rows": sum(not any(cells[index]["text"] for index in row) for row in table["grid"]),
                "headers": [cell["text"] for cell in cells if cell["row"] == 0],
                **({"caption": table["caption"]} if "caption" in table else {}),
            })
        return reading


def _json(raw):
    def reject_constant(_):
        raise ValueError("Unsupported JSON constant.")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=official._unique_json_object,
                      parse_constant=reject_constant)


def _authenticate(store, receipt, key, png, config, simulation) -> OCRPageText:
    try:
        call_id, run_id = receipt["call_id"], receipt["run_id"]
        raw_ref = receipt["raw_response_ref"]
        if (receipt["schema_version"] != _SCHEMA or receipt["key"] != key or receipt["simulated"] is not simulation
                or not _ID.fullmatch(call_id) or not _ID.fullmatch(run_id)
                or re.fullmatch(rf"runs/{run_id}/artifacts/[0-9a-f]{{32}}-ocr-response-raw-{call_id}\.bin", raw_ref["path"]) is None
                or raw_ref["sha256"] != receipt["response_sha256"]
                or not 0 < raw_ref["size_bytes"] <= official.MAX_RESPONSE_BYTES):
            raise ValueError("Invalid OCR receipt.")
        for field in ("request_ref", "validation_ref"):
            if re.fullmatch(rf"runs/{run_id}/artifacts/[0-9a-f]{{32}}-capture\.json", receipt[field]["path"]) is None:
                raise ValueError("OCR capture belongs to a different run.")
        request = store.read_json(receipt["request_ref"])
        validation = store.read_json(receipt["validation_ref"])
        accepted = validation["validated_output"]
        body, _ = official.multipart(png, key["rendered_png_sha256"], config["adapter"]["purpose"])
        if (request["call_id"] != call_id or request["operation"] != _OPERATION or request["purchase_key"] != digest(key)
                or request["identity"] != _identity(key) or request["body_sha256"] != sha256(body).hexdigest()
                or request["engine_fingerprint"] != config["adapter"]["expected_engine_fingerprint"]
                or validation["call_id"] != call_id or validation["validation_status"] != "passed"
                or validation["validated_output_hash"] != digest(accepted) or accepted["call_id"] != call_id
                or accepted["actual_external_call"] is simulation or accepted["response_raw_ref"] != raw_ref
                or accepted["response_raw_sha256"] != receipt["response_sha256"]):
            raise ValueError("OCR captures conflict with the receipt.")
        raw = store.read_bytes(raw_ref)
        payload = _json(raw)
        if official.returned_billable_pages(200, payload, config["adapter"]["purpose"]) != 1:
            raise ValueError("Unknown OCR page fee.")
        # PNG IHDR follows the 8-byte signature and the first chunk header.
        width, height = int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")
        result = parse_ocr_response(payload, width=width, height=height, image_sha256=key["rendered_png_sha256"],
                                    identity=_identity(key), config=config, call_id=call_id)
        text = _ocr_text(result)
        if digest(text) != receipt["text_sha256"]:
            raise ValueError("OCR result changed.")
        return OCRPageText(text, result.get("tables", ()),
                           layout_findings=result.get("layout_validation", {}).get("findings", ()))
    except (OSError, StorageError, KeyError, TypeError, ValueError, ProviderFailure,
            official.MaterialDeepSeekOCRFailure, MaterialOCRQualityFailure):
        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_CACHE_INTEGRITY") from None


def _cached(store, path, key, png, config, simulation):
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        receipt = _json(raw)
    except (ValueError, UnicodeError):
        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_CACHE_INTEGRITY") from None
    from .tender_ocr_recovery import RECEIPT_SCHEMA, authenticate_receipt

    if not simulation and isinstance(receipt, dict) and receipt.get("schema_version") == RECEIPT_SCHEMA:
        return receipt, authenticate_receipt(store, receipt, key, png, config)
    return receipt, _authenticate(store, receipt, key, png, config, simulation)


def probe_tender_pdf(row, store, guard=lambda: None, *, page_overrides=None) -> dict:
    """Count native, scan and authenticated official-cache pages without dispatch."""
    from .tender_ocr_overrides import overrides_for_source

    path = _verify_source(row, store)
    config = ocr_configuration()
    archive = _cache_directory(store, row["sha256"], config["engine_fingerprint_sha256"], simulation=False)
    candidates = {int(match[1]) for item in archive.glob("p*-*.json")
                  if (match := re.fullmatch(r"p([1-9][0-9]{0,8})-[0-9a-f]{32}\.json", item.name))}
    overrides = overrides_for_source(page_overrides, row["sha256"]) if page_overrides is not None else {}
    rotations = {page: spec["rotate_cw"] for page, spec in overrides.items() if spec["rotate_cw"]}
    native = scanned = cached = override_cached = 0
    with pdf_pages(path, guard, render=candidates | overrides.keys(), rotations=rotations) as (total, pages):
        if overrides and max(overrides) > total:
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_OVERRIDE_INVALID")
        for page in pages:
            native += page.has_native_text
            scanned += page.image_only
            override = overrides.get(page.number)
            if override is not None and page.png is None:
                raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_OVERRIDE_INVALID")
            if page.png is not None:
                page_config = ocr_configuration(purpose=override["purpose"]) if override is not None else config
                key = _key(row, page, page_config)
                receipt, intent, _ = _paths(store, key, simulation=False)
                found = (_cached(store, receipt, key, page.png, page_config, False) if override is None
                         else _override_cached_receipt(store, receipt, intent, key, page.png, page_config)) is not None
                cached += found
                override_cached += found and override is not None
    _verify_source(row, store)
    info = {"total_pages": total, "native_text_pages": native, "image_only_pages_count": scanned,
            "cached_ocr_pages_count": cached}
    if page_overrides is not None:
        info.update(override_pages_count=len(overrides), cached_override_pages_count=override_cached)
    return info


@contextmanager
def _page_lock(path, guard):
    with ExitStack() as stack:
        while True:
            guard()
            try:
                stack.enter_context(process_lock(path))
                break
            except RunLockedError:
                sleep(0.10)
        yield


def _identity(key):
    return {**key, "locator": f"pdf/page[{key['page']}]", "image_sha256": key["rendered_png_sha256"]}


def _call_receipt(run_id, key, result, simulation, request_ref, validation_ref):
    return {"schema_version": _SCHEMA, "key": key, "simulated": simulation, "run_id": run_id,
            "call_id": result["call_id"], "raw_response_ref": result["response_raw_ref"],
            "response_sha256": result["response_raw_sha256"], "text_sha256": digest(_ocr_text(result)),
            "request_ref": request_ref, "validation_ref": validation_ref}


def _prior_receipt(ctx, intent_path, key, simulation, *, unread_page=None):
    try:
        raw = intent_path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        intent = _json(raw)
        run_id, call_id = intent["run_id"], intent["call_id"]
        if (intent["schema_version"] != _INTENT or intent["key"] != key or intent["simulated"] is not simulation
                or not _ID.fullmatch(run_id) or not _ID.fullmatch(call_id) or not _SHA.fullmatch(intent["input_hash"])):
            raise ValueError("Invalid OCR intent.")
        store = ctx.executor.store
        quota = getattr(store, "quota", None)
        read_state = getattr(store, "read_purchase_state", store.read_state)
        state = read_state(run_id)
        budget = state.get("call_budget", {})
        call_budget_summary(budget)
        reservation = next((row for row in budget.get("reservations", []) if row["call_id"] == call_id), None)
        dispatched = (quota.db.semi_finished_ocr_dispatched(quota.claim, run_id, call_id)
                      if quota else reservation is not None)
        if not dispatched:
            return None
        if (reservation is None or reservation["input_hash"] != intent["input_hash"]
                or reservation["node_key"] != "SEMI_FINISHED" or reservation["call_attempt"] != 1):
            raise ValueError("OCR intent conflicts with its durable reservation.")
        captures = [item for node in state["nodes"] if node["key"] == "SEMI_FINISHED"
                    for attempt in node["attempts"] if attempt["attempt_id"] == reservation["node_attempt_id"]
                    for item in attempt.get("captures", []) if item["status"] == "captured"]
        validated = next((item for item in captures if item["name"] == "validation-" + call_id), None)
        request = next((item for item in captures if item["name"] == "request-" + call_id), None)
        if validated is None:
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_ALREADY_ATTEMPTED")
        if request is None:
            raise ValueError("OCR dispatch request capture was lost.")
        saved = store.read_json(validated["ref"])
        if saved["validation_status"] != "passed":
            if unread_page is not None and saved.get("error_code") == TEXT_UNREADABLE:
                from .tender_ocr_recovery import authenticate_unread_attempt

                response = next((item for item in captures if item["name"] == "response-" + call_id), None)
                if response is None or any(item["hash"] != item["ref"]["sha256"] for item in (request, response, validated)):
                    raise ValueError("Unread OCR capture was lost or changed.")
                png, config = unread_page
                receipt = {"key": key, "run_id": run_id, "call_id": call_id,
                           "request_ref": request["ref"], "response_ref": response["ref"],
                           "validation_ref": validated["ref"],
                           "response_sha256": store.read_json(response["ref"])["raw_received_sha256"]}
                if unread := authenticate_unread_attempt(store, receipt, intent, png, config):
                    return unread
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_ALREADY_ATTEMPTED")
        result = saved["validated_output"]
        if (saved["call_id"] != call_id or result["call_id"] != call_id or saved["validated_output_hash"] != digest(result)
                or result["image_sha256"] != key["rendered_png_sha256"] or result["actual_external_call"] is simulation):
            raise ValueError("Invalid OCR recovery record.")
        return _call_receipt(run_id, key, result, simulation, request["ref"], validated["ref"])
    except (OSError, StorageError, ProviderBudgetLedgerError, KeyError, TypeError, ValueError):
        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_LEDGER_INVALID") from None


def ocr_run_reserve(ctx) -> Decimal:
    budget = ctx.executor.store.read_state(ctx.run_id).get("call_budget", {})
    try:
        call_budget_summary(budget)
    except ProviderBudgetLedgerError:
        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_LEDGER_INVALID") from None
    return sum((Decimal(row["estimated_upper_usd"]) for row in budget.get("reservations", [])
                if row.get("call_kind") == "ocr" or (row["node_key"] == "SEMI_FINISHED"
                                                       and row["input_usd_per_million"] is None)), start=Decimal(0))


def _admit(ctx, intent_path, key, call_id, input_hash, simulation, guard):
    guard()
    cap, pages = OCR_CAP, MAX_PAID_PAGES
    if not simulation:
        budget = RunBudget.from_dict(ctx.execution_config["platform_budget"])
        cap, pages = min(cap, budget.max_estimated_usd), min(pages, budget.max_ocr_pages)
    spent = ocr_run_reserve(ctx)
    if spent + PAGE_RESERVE > min(cap, PAGE_RESERVE * pages):
        raise ProviderFailure("SEMI_FINISHED_OCR_BUDGET_EXCEEDED")
    atomic_json(intent_path, {"schema_version": _INTENT, "key": key, "call_id": call_id,
                             "run_id": ctx.run_id, "simulated": simulation, "input_hash": input_hash})
    ctx.reserve_call(call_id, 1, PAGE_RESERVE, str(cap), pages, input_hash=input_hash, call_kind="ocr")


def _recognize(ctx, page, work, key, config, receipt_path, intent_path, simulation, guard, credential, *, allow_unread=False):
    from .semi_finished_inputs import write_binding

    path = write_binding(work, "scan-" + digest(key)[:24] + ".png", page.png)["path"]
    try:
        result = official.recognize(ctx, image_path=path, image_sha256=key["rendered_png_sha256"],
                                    identity=_identity(key), options=config["adapter"], purchase_key=digest(key),
                                    operation=_OPERATION, validate_result=_ocr_text, guard=guard, credential=credential,
                                    reserve=lambda call_id, input_hash: _admit(ctx, intent_path, key, call_id,
                                                                              input_hash, simulation, guard))
    except official.MaterialDeepSeekOCRFailure as failure:
        if not allow_unread or failure.code != TEXT_UNREADABLE:
            raise
        guard()
        try:
            prior = _prior_receipt(ctx, intent_path, key, simulation, unread_page=(page.png, config))
        except ProviderFailure as exc:
            if exc.code == "SEMI_FINISHED_TENDER_OCR_ALREADY_ATTEMPTED":
                raise failure from None
            raise
        if not isinstance(prior, UnreadOCR):
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_LEDGER_INVALID") from None
        return prior.receipt, prior
    receipt = _call_receipt(ctx.run_id, key, result, simulation, result["request_ref"], result["validation_ref"])
    store = ctx.executor.store
    text = _authenticate(store, receipt, key, page.png, config, simulation)
    guard()
    atomic_json(receipt_path, receipt)
    return receipt, text


def _source_page_lock(store, key):
    return store.resolve(f"tender-ocr-page-locks/{key['source_sha256'][:32]}/p{key['page']}.lock")


def _check_cross_version_intents(store, key, *, allowed_intent=None, simulation=False):
    """Block dispatch for an existing intent under a different render or policy."""
    cache = store.resolve("tender-ocr-test-cache" if simulation else "tender-ocr-cache")
    admitted = allowed_intent is None
    for candidate in cache.glob(f"*/p{key['page']}-*"):
        if candidate.suffix not in {".intent", ".json"}:
            continue
        try:
            record = _json(candidate.read_bytes())
            previous = record["key"]
            expected = _paths(store, previous, simulation)[0 if candidate.suffix == ".json" else 1]
            if expected != candidate or previous["page"] != key["page"]:
                raise ValueError("OCR purchase identity disagrees with the controlled path.")
        except (OSError, KeyError, TypeError, ValueError):
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_LEDGER_INVALID") from None
        if previous["source_sha256"] == key["source_sha256"] and previous != key:
            if candidate.suffix != ".intent" or record != allowed_intent or admitted:
                raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_RECOVERY_REQUIRED")
            admitted = True
    if not admitted:
        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_OVERRIDE_INVALID")


def _override_cached_receipt(store, receipt_path, intent_path, key, png, config):
    found = _cached(store, receipt_path, key, png, config, False)
    if found is not None:
        receipt, _text = found
        try:
            request = store.read_json(receipt["request_ref"])
            expected = {"schema_version": _INTENT, "key": key, "run_id": receipt["run_id"], "call_id": receipt["call_id"],
                        "simulated": False, "input_hash": request["body_sha256"]}
            if receipt["schema_version"] != _SCHEMA or _json(intent_path.read_bytes()) != expected:
                raise ValueError("Overwrite intent does not match the immutable receipt and request.")
        except (StorageError, OSError, KeyError, TypeError, ValueError):
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_LEDGER_INVALID") from None
    return found


def _override_cache_state(ctx, receipt_path, intent_path, key, png, config):
    store = ctx.executor.store
    found = _override_cached_receipt(store, receipt_path, intent_path, key, png, config)
    if found is None and not intent_path.exists():
        return None
    try:
        prior = _prior_receipt(ctx, intent_path, key, simulation=False)
    except ProviderFailure as exc:
        if found is not None and exc.code == "SEMI_FINISHED_TENDER_OCR_ALREADY_ATTEMPTED":
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_LEDGER_INVALID") from None
        raise
    if found is not None:
        if prior != found[0]:
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_LEDGER_INVALID")
        return found
    if prior is None:
        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_ALREADY_ATTEMPTED")
    return prior, _authenticate(store, prior, key, png, config, False)


def _match_recovered(found, recovered):
    if recovered is None:
        return
    receipt, text = found
    if isinstance(recovered, UnreadOCR):
        expected_receipt = recovered.receipt
        consistent = isinstance(text, UnreadOCR) and text.intent == recovered.intent
    else:
        expected_receipt, expected_text = recovered
        consistent = text == expected_text
    if (not consistent or any(receipt[field] != expected_receipt[field]
                              for field in ("run_id", "call_id", "response_sha256"))):
        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_RECOVERY_INVALID")


def _read_purchase(ctx, page, work, key, config, guard, credential, *, simulation, dispatch,
                   recovered=None, allowed_intent=None):
    store = ctx.executor.store
    receipt_path, intent_path, lock_path = _paths(store, key, simulation)
    cached = "simulated_cached" if simulation else "cached"
    with _page_lock(lock_path, guard):
        if allowed_intent is not None:
            _check_cross_version_intents(store, key, allowed_intent=allowed_intent, simulation=simulation)
        if found := _cached(store, receipt_path, key, page.png, config, simulation):
            if allowed_intent is not None and _prior_receipt(ctx, intent_path, key, simulation) != found[0]:
                raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_LEDGER_INVALID")
            _match_recovered(found, recovered)
            return (*found, cached)
        if not dispatch:
            return None
        if not simulation and getattr(store, "quota", None) is None:
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_PLATFORM_REQUIRED")
        prior = _prior_receipt(ctx, intent_path, key, simulation, unread_page=(page.png, config))
        if isinstance(prior, UnreadOCR):
            _match_recovered((prior.receipt, prior), recovered)
            return prior.receipt, prior, cached
        if prior is not None:
            text = _authenticate(store, prior, key, page.png, config, simulation)
            _match_recovered((prior, text), recovered)
            guard()
            atomic_json(receipt_path, prior)
            return prior, text, cached
        if recovered is not None:
            if isinstance(recovered, UnreadOCR) or recovered[0]["key"] != key:
                raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_RECOVERY_INVALID")
            receipt, text = recovered
            guard()
            record = ctx.capture("semi-finished-tender-ocr-recovered-page", receipt)
            if record["status"] != "captured":
                raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_DIAGNOSTICS_REQUIRED")
            guard()
            atomic_json(receipt_path, receipt)
            return receipt, text, cached
        if not simulation and allowed_intent is None:
            _check_cross_version_intents(store, key)
        result = _recognize(ctx, page, work, key, config, receipt_path, intent_path, simulation, guard, credential,
                            allow_unread=True)
        return (*result, "simulated" if simulation else "live")


def _read_page(ctx, row, page, work, config, backend, guard, credential, recovered=None, override=None, *, on_empty=None):
    store = ctx.executor.store
    simulated = backend == "offline" and getattr(store, "ocr_transport", None) is not None
    formal = backend == "deepseek" and getattr(store, "ocr_transport", None) is None
    key = _key(row, page, config)
    with _page_lock(_source_page_lock(store, key), guard):
        if override is not None:
            if (key != override.key or recovered is not None or not formal or getattr(store, "quota", None) is None):
                raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_OVERRIDE_INVALID")
            receipt_path, intent_path, lock_path = _paths(store, key, False)
            with _page_lock(lock_path, guard):
                _check_cross_version_intents(store, key, allowed_intent=override.allowed_intent)
                if found := _override_cache_state(ctx, receipt_path, intent_path, key, page.png, config):
                    if not receipt_path.exists():
                        guard()
                        atomic_json(receipt_path, found[0])
                    return (*found, "cached")
                return (*_recognize(ctx, page, work, key, config, receipt_path, intent_path, False, guard, credential), "live")
        if isinstance(recovered, OCRFallback):
            if not formal:
                raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_RECOVERY_INVALID")
            rich = recovered.rich
        else:
            found = _read_purchase(ctx, page, work, key, config, guard, credential, simulation=False,
                                   dispatch=formal, recovered=recovered)
            if found is None and simulated:
                found = _read_purchase(ctx, page, work, key, config, guard, credential, simulation=True, dispatch=True)
            if found is None:
                raise ProviderFailure("SEMI_FINISHED_TENDER_NATIVE_TEXT_REQUIRED" if backend == "offline"
                                      else "SEMI_FINISHED_TENDER_OCR_CONFIGURATION_INVALID")
            _, rich, decision = found
            if not isinstance(rich, UnreadOCR):
                return found
            if on_empty is not None:
                on_empty(decision)

        text_config = ocr_configuration(purpose=TEXT_PURPOSE)
        text_key = _key(row, page, text_config)
        alternate = recovered.text if isinstance(recovered, OCRFallback) else None
        result = _read_purchase(ctx, page, work, text_key, text_config, guard, credential, simulation=simulated,
                                dispatch=True, recovered=alternate, allowed_intent=rich.intent)
        receipt, text, decision = result
        guard()
        audit = ctx.capture("semi-finished-tender-ocr-text-fallback", {
            **text_key, "source_id": row["source_id"], "purpose": TEXT_PURPOSE, "result_source": decision,
            "rich_run_id": rich.receipt["run_id"], "rich_call_id": rich.receipt["call_id"],
            "rich_response_sha256": rich.receipt["response_sha256"], "run_id": receipt["run_id"],
            "call_id": receipt["call_id"], "response_sha256": receipt["response_sha256"],
            "validation_status": "failed" if isinstance(text, UnreadOCR) else "passed",
        })
        if audit["status"] != "captured":
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_DIAGNOSTICS_REQUIRED")
        return result


def read_tender_pdf(ctx, row, work, backend, guard, credential=None, *, is_main=True,
                    overrides=None, recoveries=None, on_progress=None, verified_cache_sink=None):
    """Freeze scan readings in physical order, with an explicit record for unread annex pages."""
    config = ocr_configuration()
    text_fingerprint = ocr_configuration(purpose=TEXT_PURPOSE)["engine_fingerprint_sha256"]
    frozen = ctx.execution_config.get("semi_finished_ocr")
    if backend == "deepseek" and frozen != config:
        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_CONFIGURATION_CHANGED")
    store = ctx.executor.store
    page_num = None
    total = 0
    scans, unread_pages = [], []
    ordinary_texts: list[str] = []
    symbol_counts: dict[str, int] = {}
    dispatches, readings = Counter(), Counter()
    native = blank = flagged = symbols = 0

    def publish(event, **extra):
        if on_progress is not None:
            on_progress(event=event, total_pages=total, page=page_num, ocr_done=len(scans) + len(unread_pages),
                        ocr_live=readings["live"] + readings["simulated"],
                        ocr_cached=readings["cached"] + readings["simulated_cached"], **extra)

    def record_dispatch(decision):
        dispatches[decision] += 1

    def track_page(number):
        nonlocal page_num
        page_num = number

    try:
        from .tender_ocr_recovery import CONFIG_KEY, certify_origin
        from .tender_ocr_overrides import CONFIG_KEY as OVERRIDES_KEY

        path = _verify_source(row, store)
        page_overrides = {page: choice for (sha, page), choice in (overrides or {}).items() if sha == row["sha256"]}
        declared = {item["page"] for item in ctx.execution_config.get(OVERRIDES_KEY, [])
                    if item["source_sha256"] == row["sha256"]}
        if set(page_overrides) != declared:
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_OVERRIDE_INVALID")
        rotations = {page: choice.spec["rotate_cw"] for page, choice in page_overrides.items() if choice.spec["rotate_cw"]}

        recovery = ctx.execution_config.get(CONFIG_KEY) or {}
        if recoveries is None:
            if "sources" in recovery:
                raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_RECOVERY_INVALID")
            recovered = {}
            if backend == "deepseek" and recovery.get("source_sha256") == row["sha256"]:
                recovered = certify_origin(ctx, row, config, guard, overrides=page_overrides)
        else:
            recovered = {page: value for (sha, page), value in recoveries.items() if sha == row["sha256"]}
        with pdf_pages(path, guard, render=True, rotations=rotations, on_page=track_page) as (total, pages):
            publish("pdf_open")
            for page in pages:
                native += page.has_native_text
                blank += page.blank
                flagged += bool(page.pua_symbol_count)
                symbols += page.pua_symbol_count
                if page.pua_symbol_count:
                    symbol_counts[str(page.number)] = page.pua_symbol_count
                ordinary_texts.append("" if page.image_only else page.native_text)
                if not page.image_only:
                    continue
                publish("ocr_page_start")
                override = page_overrides.get(page.number)
                page_config = ocr_configuration(purpose=override.spec["purpose"]) if override is not None else config
                receipt, text, decision = _read_page(ctx, row, page, work, page_config, backend, guard, credential,
                                                     recovered=recovered.get(page.number), override=override,
                                                     on_empty=record_dispatch)
                record_dispatch(decision)
                if isinstance(text, UnreadOCR):
                    # Preserve fail-fast when the main tender has produced zero readable pages so far
                    # (e.g. broken/corrupted scan-only PDF), while letting an isolated unreadable
                    # graphic/divider/stamp page inside a readable main tender degrade to visual inspection.
                    if is_main and native == 0 and not scans:
                        raise ProviderFailure(TEXT_UNREADABLE)
                    unread_pages.append({"source_id": row["source_id"], "source_sha256": row["sha256"],
                                         "page": page.number, "rendered_png_sha256": receipt["key"]["rendered_png_sha256"],
                                         "reason": TEXT_UNREADABLE})
                    publish("ocr_page_unread", error_code=TEXT_UNREADABLE)
                    continue
                readings[decision] += 1
                purpose = TEXT_PURPOSE if receipt["key"]["engine_fingerprint_sha256"] == text_fingerprint else RICH_PURPOSE
                metadata = {"purpose": purpose} if purpose == TEXT_PURPOSE else {}
                if override is not None:
                    metadata = {"rotate_cw": override.spec["rotate_cw"], "purpose": override.spec["purpose"]}
                    guard()
                    applied = ctx.capture("semi-finished-ocr-page-override-applied", {
                        **receipt["key"], **metadata, "origin_run_id": override.spec["origin_run_id"],
                        "origin_call_id": override.spec["origin_call_id"], "call_id": receipt["call_id"],
                        "response_sha256": receipt["response_sha256"], "result_source": decision,
                    })
                    if applied["status"] != "captured":
                        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_DIAGNOSTICS_REQUIRED")
                if text.tables:
                    metadata["tables"] = text.tables
                findings = [finding for finding in text.layout_findings if finding["code"] == OCR_TABLE_TRAILING_CELLS_PADDED]
                if findings:
                    metadata["layout_findings"] = findings
                scans.append({"source_id": row["source_id"], **receipt["key"], **metadata, "reading_source": _SOURCE,
                              "response_sha256": receipt["response_sha256"], "text": str(text)})
                publish("ocr_page_done")
        if row["role"] == "tender" and not (native or scans or unread_pages):
            raise ProviderFailure("SEMI_FINISHED_TENDER_NATIVE_TEXT_REQUIRED")
        _verify_source(row, store)
        if verified_cache_sink is not None:
            verified_cache_sink[row["source_id"]] = {
                "source_sha256": row["sha256"],
                "role": row.get("role", "tender"),
                "reading_version": PDF_READING_POLICY_CURRENT,
                "ocr_entries_sha256": digest(sorted(
                    [s["page"], s["rendered_png_sha256"], int(s.get("rotate_cw", 0))] for s in scans
                )),
                "unread_entries_sha256": digest(sorted(
                    [u["page"], u["rendered_png_sha256"]] for u in unread_pages
                )),
                "ordinary_texts": ordinary_texts,
                "symbol_counts": symbol_counts,
            }
        publish("pdf_done")
    except (ProviderFailure, official.MaterialDeepSeekOCRFailure, RunBudgetExceeded, StorageError, OSError) as exc:
        code = getattr(exc, "code", "SEMI_FINISHED_TENDER_OCR_STORAGE_ERROR")
        ctx.capture("semi-finished-tender-ocr-error", {"source_id": row["source_id"], "source_sha256": row["sha256"],
                    "source_title": ocr_source_title(row), "page": page_num, "error_code": code,
                    "read_scan_pages": len(scans)}, partial=True)
        publish("ocr_page_failed", error_code=code)
        if code.startswith("RUN_BUDGET_") or code == "SEMI_FINISHED_OCR_BUDGET_EXCEEDED":
            raise ProviderFailure("SEMI_FINISHED_OCR_BUDGET_EXCEEDED") from None
        if isinstance(exc, ProviderFailure) and code not in {"SEMI_FINISHED_TENDER_OCR_ALREADY_ATTEMPTED",
                                                              TEXT_UNREADABLE}:
            raise
        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_FAILED") from None
    return scans, unread_pages, {"source_id": row["source_id"], "total_pages": total, "native_text_pages": native,
                                 "blank_pages": blank, "pua_symbol_pages": flagged, "pua_symbol_count": symbols,
                                 "unread_native_pages": total - native - blank - len(scans) - len(unread_pages),
                                 "ocr_read_pages": len(scans), "ocr_unread_pages": len(unread_pages),
                                 "ocr_live_pages": readings["live"] + readings["simulated"],
                                 "ocr_calls": dispatches["live"], "ocr_cache_hits": readings["cached"],
                                 "simulated_ocr_calls": dispatches["simulated"],
                                 "simulated_ocr_cache_hits": readings["simulated_cached"]}
