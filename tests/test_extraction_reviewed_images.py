"""N2 consumption of source-reviewed native images from frozen N1."""
from copy import deepcopy

from docx import Document
from PIL import Image
import pytest

from company_bid.chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from company_bid.extraction import PlanningError, extract_requirements
from company_bid.planning import verify_extraction_inputs
from company_bid.reading import read_documents
from test_reading import pdf, source, text
from test_source_selected_citations import Context, fixture, no_call
from test_source_selector_wire import raw_for


def reviewed_image_input(tmp_path, file_format):
    if file_format == "docx":
        image = tmp_path / "logo.png"
        Image.new("RGB", (40, 30), "blue").save(image)
        path = tmp_path / "tender.docx"
        doc = Document()
        doc.add_picture(str(image))
        doc.add_paragraph("投标人须提交设备巡检计划。")
        doc.save(path)
        locator = "word/document.xml/body/block[0]/image[0]"
    else:
        path = tmp_path / "tender.pdf"
        pdf(path, ["IMAGE", text("A signed inspection plan is required.")])
        locator = "pdf/page[1]/image[0]"
    manifest, _ = fixture(tmp_path)
    manifest["sources"][0].update(source(path, source_id="T"))
    reading_config = {"ignored_objects": {
        f'{manifest["sources"][0]["sha256"]}::T::{locator}': "已对照原件核实无业务文字的标志，保留原图"
    }}
    parsed = read_documents(Context(), manifest["sources"], reading_config, no_call)
    image_unit = parsed["documents"][0]["units"][0]
    assert image_unit["coverage"]["status"] == "empty"
    assert image_unit["blocks"][0]["locator"] == locator
    return manifest, parsed, image_unit


def automatic_context():
    context = Context()
    context.execution_config = {"run_purpose": DEFAULT_AUTOMATIC_CHAIN}
    return context


@pytest.mark.parametrize("file_format", ["docx", "pdf"])
def test_reviewed_native_image_keeps_coverage_and_uses_no_extraction_call(tmp_path, file_format):
    manifest, parsed, image_unit = reviewed_image_input(tmp_path, file_format)
    original = deepcopy(parsed)
    image = image_unit["blocks"][0]
    requests = []

    def extract_text(ctx, task, unit_id, payload, validate):
        assert task == "extract_requirements"
        blocks = payload["window"]["blocks"]
        assert all(block["kind"] == "paragraph" for block in blocks)
        requests.append(unit_id)
        return validate(raw_for(payload["window"], [blocks[0]["block_id"]]))

    extracted = extract_requirements(automatic_context(), parsed, manifest, extract_text, {},
                                     request_max_input_chars=30000)
    coverage = extracted["coverage"]["units"][0]
    assert coverage["unit_id"] == image_unit["unit_id"]
    assert coverage["reading_status"] == "empty"
    assert coverage["block_ids"] == [image["block_id"]]
    image_window_id, = coverage["window_ids"]
    text_window_id, = requests
    assert text_window_id != image_window_id
    result, = [result for result in extracted["window_results"] if result["window_id"] == image_window_id]
    assert result["raw_model_candidate"] is None and result["live_confirmation"] is None
    assert result["processing"]["processing_declaration"] == "no_model_call_retained_reviewed_images"
    assert result["processing"]["counts"] == {"supplied": 0, "ignored_by_frozen_reader": 1, "safe_footer": 0}
    assert result["processing"]["blocks"][0]["locator"] == image["locator"]
    assert result["validated"]["requirements"] == [] and result["validated"]["format_chapters"] == []
    assert parsed == original
    verify_extraction_inputs(extracted, parsed, manifest, degrade=True)


@pytest.mark.parametrize("defect", [
    "unreviewed_drawing", "wrong_locator", "blank_reason", "partial_image_review", "duplicate_review",
    "unread_object", "unmapped_glyph", "unverified_ocr_replacement", "missing_image_ref",
    "unexpected_text", "paragraph", "table",
])
def test_empty_unit_without_exact_native_image_exclusion_fails_before_any_request(tmp_path, defect):
    manifest, parsed, unit = reviewed_image_input(tmp_path, "docx")
    coverage = unit["coverage"]
    image = unit["blocks"][0]
    if defect == "unreviewed_drawing":
        coverage["ignored_objects"].clear()
    elif defect == "wrong_locator":
        coverage["ignored_objects"][0]["locator"] += "/different-object"
    elif defect == "blank_reason":
        coverage["ignored_objects"][0]["reason"] = " "
    elif defect == "partial_image_review":
        unit["blocks"].append({**image, "locator": unit["locator"] + "/image[1]", "block_id": "another-image"})
        coverage["image_count"] += 1
    elif defect == "duplicate_review":
        coverage["ignored_objects"] *= 2
    elif defect == "unread_object":
        coverage["unread_objects"] = [image["locator"]]
    elif defect == "unmapped_glyph":
        coverage["unmapped_glyphs"] = [{"locator": image["locator"]}]
    elif defect == "unverified_ocr_replacement":
        coverage["transformations"] = [{"kind": "ocr_local_image_degraded", "locator": image["locator"]}]
    elif defect == "missing_image_ref":
        image["image_ref"] = None
    elif defect == "unexpected_text":
        image["text"] = "工程图中的设计参数"
    elif defect == "paragraph":
        image.update(kind="paragraph", text="投标人须提交证明。")
    elif defect == "table":
        image.update(kind="table", rows=[["名称", "限值"]])

    with pytest.raises(PlanningError, match="EMPTY_UNIT_CONTAINS_BLOCKS"):
        extract_requirements(automatic_context(), parsed, manifest, no_call, {}, document_map_call=no_call)
