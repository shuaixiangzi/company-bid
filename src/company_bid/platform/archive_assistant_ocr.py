"""Read a confirmed scan once. Cache hits replay the original wire against the actual image."""

from __future__ import annotations

from decimal import Decimal
from hashlib import sha256
from contextlib import closing
import json
import logging
import re
from uuid import uuid4

from .. import material_deepseek_ocr as official
from ..material_ocr_quality import MaterialOCRQualityFailure
from ..provider import ProviderFailure
from ..storage import StorageError, atomic_json, digest
from . import archive_assistant_provider as provider
from . import tender_ocr
from .archive_assistant_provider import ArchiveAssistantError
from .offline import ocr_transport
from .quotas import standalone_slot


_LOGGER = logging.getLogger(__name__)


def _directory(library, image_sha, mode):
    return library.store.resolve(f"assistant-ocr/{mode}/{image_sha[:2]}/{image_sha}")


def _integrity():
    return ArchiveAssistantError(409, "assistant_ocr_cache_integrity", "识别凭据与原图不一致，请核对受控文件。")


def _image(path, image_sha):
    try:
        return official._image(path, image_sha)[1:]
    except official.MaterialDeepSeekOCRFailure:
        raise _integrity() from None


def _parsed(raw, image_sha, width, height, call_id):
    config = tender_ocr.ocr_configuration()["adapter"]
    payload = tender_ocr._json(raw)
    result = official.parse_response(payload, width=width, height=height, image_sha256=image_sha,
                                     identity={"image_sha256": image_sha}, options=config, call_id=call_id)
    return tender_ocr._ocr_text(result)


def _previous_tender(library, image, image_sha):
    directory = library.store.resolve("tender-ocr-cache")
    if not directory.exists():
        return None
    latest = tender_ocr.ocr_config_version(tender_ocr.ocr_configuration())
    policies = (tender_ocr.ocr_configuration(version=version, purpose=purpose)
                for purpose in ("rich_layout_recognition", "text_recognition") for version in range(1, latest + 1))
    configs = {config["engine_fingerprint_sha256"]: config for config in policies}
    prior_purchase = False
    for path in directory.glob("*/p*-*"):
        if path.suffix not in {".json", ".intent"}:
            continue
        record = tender_ocr._json(path.read_bytes())
        key = record["key"]
        if key["rendered_png_sha256"] != image_sha:
            continue
        prior_purchase = True
        if path.suffix == ".json":
            if path != tender_ocr._paths(library.store, key, False)[0]:
                raise _integrity()
            _, text = tender_ocr._cached(library.store, path, key, image, configs[key["engine_fingerprint_sha256"]], False)
            return str(text)
    if prior_purchase:
        raise ArchiveAssistantError(409, "assistant_ocr_prior_intent", "此页已有官网识别记录待核，请核对原调用。")
    return None


def _hit(library, image, image_sha, width, height, mode):
    folder = _directory(library, image_sha, mode)
    path = folder / "success.json"
    if not path.exists():
        return None
    receipt = tender_ocr._json(path.read_bytes())
    request = tender_ocr._json((folder / "intent.json").read_bytes())
    body, _ = official.multipart(image, image_sha)
    if (request["image_sha256"] != image_sha or request["mode"] != mode
            or request["request_sha256"] != sha256(body).hexdigest()
            or request["call_id"] != receipt["call_id"] or receipt["intent_sha256"] != digest(request)
            or request["engine"] != official.engine_fingerprint(tender_ocr.ocr_configuration()["adapter"])):
        raise _integrity()
    call_id = request["call_id"]
    reference = receipt["raw_response"]
    if (not re.fullmatch(r"[0-9a-f]{32}", call_id) or
            not re.fullmatch(rf"runs/{call_id}/artifacts/[0-9a-f]{{32}}-ocr-response\.bin", reference["path"])):
        raise _integrity()
    if mode == "deepseek":
        with closing(provider._ledger(library)) as ledger:
            row = ledger.execute("SELECT evidence, state FROM calls WHERE call_id=? AND operation='archive_ocr'",
                                 (call_id,)).fetchone()
        if not row or row[1] != "completed":
            raise _integrity()
        capture = json.loads(row[0])
        if (capture["raw_response"] != reference or capture["image_sha256"] != image_sha
                or library.store.read_bytes(capture["request"]) != body):
            raise _integrity()
    raw = library.store.read_bytes(reference)
    text = _parsed(raw, image_sha, width, height, receipt["call_id"])
    if digest(text) != receipt["text_sha256"]:
        raise _integrity()
    return text


def lookup(library, png_path, image_sha, backend):
    image, width, height = _image(png_path, image_sha)
    try:
        if backend == "deepseek":
            from . import dashscope_ocr

            engine = dashscope_ocr.configured_archive_ocr_engine()
            if engine == "dashscope":
                ds_hit = dashscope_ocr.lookup_dashscope_cache(library, image_sha)
                if ds_hit is not None:
                    return str(ds_hit.get("text") or "")
            elif engine == "intranet_paddle":
                from . import intranet_paddle_ocr

                for tag in ("pp_structure_v3", None):
                    lan_hit = intranet_paddle_ocr.lookup_intranet_cache(
                        library, image_sha, server_engine=tag
                    )
                    if lan_hit is not None:
                        return str(lan_hit.get("text") or "")
        text = _hit(library, image, image_sha, width, height, "deepseek")
        if text is None:
            text = _previous_tender(library, image, image_sha)
        if text is None and backend == "offline":
            text = _hit(library, image, image_sha, width, height, "offline")
        return text
    except (StorageError, KeyError, TypeError, ValueError, OSError, ProviderFailure,
            MaterialOCRQualityFailure, official.MaterialDeepSeekOCRFailure) as exc:
        if isinstance(exc, ArchiveAssistantError):
            raise
        raise _integrity() from None


def _persist_verified_ocr_best_effort(library, *, image_sha256, mode, engine_fingerprint, call_id,
                                      request_sha256, response_sha256, text_sha256, cleaned_text):
    db = getattr(library, "db", None)
    if db is None or not hasattr(db, "_transaction"):
        return
    try:
        from .archive_entities import record_verified_page_ocr

        with db._transaction() as conn:
            record_verified_page_ocr(
                conn,
                image_sha256=image_sha256,
                mode=mode,
                engine_fingerprint=engine_fingerprint,
                call_id=call_id,
                request_sha256=request_sha256,
                response_sha256=response_sha256,
                text_sha256=text_sha256,
                cleaned_text=cleaned_text,
            )
    except Exception:
        pass


def certified_archive_excerpt(library, material):
    """Reuse an existing official, image-bound response for search without dispatching OCR."""
    image_sha = material["sha256"]
    db = getattr(library, "db", None)
    if db is not None and hasattr(db, "_transaction"):
        try:
            from .archive_entities import cached_page_ocr_texts

            with db._transaction() as conn:
                cached = cached_page_ocr_texts(
                    conn, [image_sha], allowed_modes=("deepseek", "tender_reuse", "dashscope")
                ).get(image_sha)
                if cached:
                    return cached[:1200]
        except Exception:
            pass
    metadata = material.get("source_metadata") or {}
    reused_tender = metadata.get("basis") == "archive_assistant_intake" and metadata.get("ocr_status") == "cached"
    official_receipt = (_directory(library, image_sha, "deepseek") / "success.json").is_file()
    if not (official_receipt or reused_tender):
        return None
    try:
        image, width, height = _image(library._checked_path(material), image_sha)
        text = _hit(library, image, image_sha, width, height, "deepseek") if official_receipt else None
        mode = "deepseek"
        if text is None and reused_tender:
            text = _previous_tender(library, image, image_sha)
            mode = "tender_reuse"
        if text:
            folder = _directory(library, image_sha, "deepseek")
            rec_path = folder / "success.json"
            intent_path = folder / "intent.json"
            if official_receipt and rec_path.is_file() and intent_path.is_file():
                rec = tender_ocr._json(rec_path.read_bytes())
                intent = tender_ocr._json(intent_path.read_bytes())
                _persist_verified_ocr_best_effort(
                    library,
                    image_sha256=image_sha,
                    mode=mode,
                    engine_fingerprint=intent.get("engine") or "unknown",
                    call_id=str(rec.get("call_id") or "unknown"),
                    request_sha256=intent.get("request_sha256"),
                    response_sha256=(rec.get("raw_response") or {}).get("sha256"),
                    text_sha256=str(rec.get("text_sha256") or digest(text)),
                    cleaned_text=text,
                )
            elif mode == "tender_reuse":
                _persist_verified_ocr_best_effort(
                    library,
                    image_sha256=image_sha,
                    mode="tender_reuse",
                    engine_fingerprint="tender_reuse",
                    call_id="tender_reuse",
                    request_sha256=None,
                    response_sha256=None,
                    text_sha256=digest(text),
                    cleaned_text=text,
                )
            return text[:1200]
        return None
    except (ArchiveAssistantError, StorageError, KeyError, TypeError, ValueError, OSError, ProviderFailure,
            MaterialOCRQualityFailure, official.MaterialDeepSeekOCRFailure) as exc:
        _LOGGER.warning("Archive search omitted an unverified OCR excerpt (%s).", type(exc).__name__)
        return None


def _result(text, status, code=None, called=0):
    return {"text": text, "ocr_status": status, "ocr_error_code": code, "called": called}


def read_page(library, png_path, image_sha, backend):
    if backend != provider.backend():
        raise ArchiveAssistantError(409, "assistant_backend_changed", "当前识别配置已变更，请重新预检。")
    if backend == "deepseek":
        from . import dashscope_ocr

        engine = dashscope_ocr.configured_archive_ocr_engine()
        if engine == "dashscope":
            res = dashscope_ocr.read_page_dashscope(library, png_path, image_sha)
            return _result(
                str(res.get("text") or ""),
                str(res.get("ocr_status") or "failed"),
                res.get("ocr_error_code"),
                called=int(res.get("called") or 0),
            )
        if engine == "intranet_paddle":
            from . import intranet_paddle_ocr

            health = intranet_paddle_ocr.check_intranet_ocr_health()
            server_engine = (health.get("engine") or "").strip().lower() or None
            res = intranet_paddle_ocr.read_page_intranet(
                library, png_path, image_sha, server_engine=server_engine
            )
            return _result(
                str(res.get("text") or ""),
                str(res.get("ocr_status") or "failed"),
                res.get("ocr_error_code"),
                called=int(res.get("called") or 0),
            )
    image, width, height = _image(png_path, image_sha)
    folder = _directory(library, image_sha, backend)
    # The session lock prevents retries in one draft. This lock covers identical uploads by other users.
    with tender_ocr._page_lock(folder / "purchase.lock", lambda: None):
        cached = lookup(library, png_path, image_sha, backend)
        if cached is not None:
            return _result(cached, "cached")
        if (folder / "intent.json").exists():
            failure = folder / "failure.json"
            code = tender_ocr._json(failure.read_bytes())["error_code"] if failure.exists() else "OCR_OUTCOME_UNKNOWN"
            return _result("", "failed", code)
        live = backend == "deepseek"
        secret = provider.credential() if live else "offline-simulated-request"
        body, media = official.multipart(image, image_sha)
        if live and secret.encode() in body:
            raise ArchiveAssistantError(422, "assistant_private_input", "图片含受限内容。")
        call_id = uuid4().hex
        intent = {"mode": backend, "call_id": call_id, "image_sha256": image_sha, "endpoint": official.ENDPOINT,
                  "request_sha256": sha256(body).hexdigest(),
                  "engine": official.engine_fingerprint(tender_ocr.ocr_configuration()["adapter"])}
        evidence = {"request": library.store.put_bytes(call_id, "ocr-request.bin", body, media), **intent}
        with standalone_slot(library.db, "ocr"):
            if live:
                # A tender worker may have dispatched or finished while this reader waited for the platform OCR slot.
                cached = lookup(library, png_path, image_sha, backend)
                if cached is not None:
                    return _result(cached, "cached")
                provider.admit(library, call_id, "archive_ocr", Decimal(".0015"), evidence)
            atomic_json(folder / "intent.json", intent)
            amount, state = None, "transport_unknown"
            try:
                if live:
                    try:
                        status, _, raw = official._transport(body, media, secret, 90)
                    except OSError:
                        raise official.MaterialDeepSeekOCRFailure("MATERIAL_OCR_TRANSPORT_OUTCOME_UNKNOWN") from None
                else:
                    identity = {"source_sha256": image_sha, "image_sha256": image_sha, "locator": "whole"}
                    recordings = {image_sha: {"whole": {"text": "离线模拟识别，仅供核对操作流程。"}}}
                    status, _, raw = ocr_transport(recordings, body, media, secret, 90, identity=identity,
                                                  image=image, width=width, height=height, purpose="rich_layout_recognition")
                payload, echo, ref = official._record_raw_response(provider.ResponseCapture(library.store, call_id), raw, secret,
                                                                   strict=True, name="ocr-response.bin")
                evidence.update(raw_response=ref, http_status=status)
                state = "response_invalid"
                pages = official.returned_billable_pages(status, payload, "rich_layout_recognition")
                if live and pages is not None:
                    amount = Decimal(".000225") * pages
                    evidence.update(currency="CNY", returned_pages=pages, page_fee_cny=str(official.PAGE_PRICE_CNY * pages))
                if echo or status != 200 or pages != 1:
                    raise official.MaterialDeepSeekOCRFailure("MATERIAL_OCR_RESPONSE_INVALID")
                text = _parsed(raw, image_sha, width, height, call_id)
                text_sha = digest(text)
                atomic_json(folder / "success.json", {"call_id": call_id, "intent_sha256": digest(intent),
                            "raw_response": ref, "text_sha256": text_sha})
                _persist_verified_ocr_best_effort(
                    library,
                    image_sha256=image_sha,
                    mode=backend,
                    engine_fingerprint=intent["engine"],
                    call_id=call_id,
                    request_sha256=intent["request_sha256"],
                    response_sha256=ref.get("sha256"),
                    text_sha256=text_sha,
                    cleaned_text=text,
                )
                state = "completed"
                return _result(text, "recognized" if live else "simulated", called=1)
            except (official.MaterialDeepSeekOCRFailure, MaterialOCRQualityFailure, ProviderFailure, ValueError) as exc:
                code = getattr(exc, "code", "MATERIAL_OCR_RESPONSE_INVALID")
                atomic_json(folder / "failure.json", {"call_id": call_id, "error_code": code})
                evidence["error_code"] = code
                return _result("", "failed", code, called=1)
            finally:
                if live:
                    provider.finish(library, call_id, state, amount, evidence)
