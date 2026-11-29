import json
from shutil import copytree
from types import SimpleNamespace
from uuid import uuid4

from docx import Document
from PIL import Image
import pytest

from company_bid import material_deepseek_ocr as official
from company_bid.ocr import DEEPSEEK_OCR_VERSION, create_ocr
from company_bid.platform.store import SnapshotStore
from company_bid.reading import read_documents
from company_bid.runtime import Executor, NodeSpec
from company_bid.storage import digest, json_bytes
from company_bid.tender_ocr_replay import authenticate_platform_tender_ocr
from test_ocr import pdf, source
from test_tender_deepseek_ocr import KEY, options, payload, region, stub, target


def chain(root, path, config, *, diagnostic=True, platform=False, reader_config=None):
    def freeze(ctx, initial):
        ref = ctx.store_bytes("original-source" + path.suffix, path.read_bytes())
        doc = {**source(path), "path": str(ctx.executor.store.resolve(ref["path"]))}
        manifest = {"sources": [doc], "source_roles": {doc["source_id"]: "tender"}, "attachments": [],
                    "project": {"project_id": initial.get("project_id")}}
        return {"source_artifacts": [ref], "manifest": manifest}

    def read(ctx, input_data):
        return read_documents(ctx, input_data["manifest"]["sources"],
                              {"ocr_version": DEEPSEEK_OCR_VERSION, **(reader_config or {})},
                              create_ocr(ctx, config))

    execution = {"pipeline": "automatic", "ocr": config, "debug_capture": True}
    if diagnostic:
        execution["run_purpose"] = "diagnostic_replay"
    if platform:
        execution.update(run_purpose="default_automatic_chain", platform_model_backend="deepseek")
    return Executor(root, [NodeSpec("N0", "freeze", freeze), NodeSpec("N1", "read", read)], execution)


def recorded_targets(ex, run_id):
    state = ex.store.read_state(run_id)
    node = state["nodes"][1]
    rows = map(json.loads, (ex.store.run_dir(run_id) / "events.jsonl").read_text(encoding="utf-8").splitlines())
    bindings = []
    for event in rows:
        if event["event"] not in {"call.completed", "call.failed"} or event.get("operation") != "tender_ocr":
            continue
        unit = node["units"][event["unit_id"]]
        prep = ex.store.read_json(unit["input_ref"])
        identity = prep["identity"]
        origin = {key: event[key] for key in ("run_id", "unit_id", "call_id", "trace_id", "span_id")}
        bindings.append({**{key: identity[key] for key in ("source_sha256", "locator", "page", "object_kind", "bbox",
                         "package_part")}, "image_sha256": identity["embedded_image_sha256"],
                         "rendered_sha256": identity["image_sha256"], "origin": {**origin,
                                                                               "raw_response_sha256": event["output_hash"]}})
    return bindings


def execute(ex, project_id=None):
    run_id = ex.create_run({"project_id": project_id})
    return run_id, ex.execute(run_id)


def registered_ocr_origin(ref, token, state, project_id):
    registration = {"project_id": project_id, **{key: state[key] for key in (
        "run_id", "parent_run_id", "initial_input_hash", "node_manifest", "config_hash", "status")}}
    record = state["nodes"][0]
    freeze = {"artifact_run_id": state["run_id"], "reused_from_run_id": None,
              "node_version": record["version"], **{key: record[key] for key in (
                  "input_hash", "output_hash", "output_ref")}}
    return ref, token, (registration, freeze)


def no_http(monkeypatch):
    monkeypatch.delenv("COMPANY_BID_DEEPSEEK_API_KEY", raising=False)
    calls = []

    def transport(*args):
        calls.append(args)
        raise AssertionError("Recorded targets must never attempt HTTP.")

    monkeypatch.setattr(official, "_transport", transport)
    return calls


def test_successful_recorded_source_revalidates_with_no_http_or_reservation(monkeypatch, tmp_path):
    path = pdf(tmp_path / "scan.pdf")
    sent = stub(monkeypatch, json_bytes(payload(region("审核要求：期限 4 天"))))
    live = chain(tmp_path / "runtime", path, options())
    old, state = execute(live)
    assert state["status"] == "succeeded" and len(sent) == 1
    old_state = (live.store.run_dir(old) / "state.json").read_bytes()
    pending_http = no_http(monkeypatch)
    binding = recorded_targets(live, old)[0]
    binding["required_text"] = ["期限4天"]
    replay = chain(live.store.root, path, options(recorded_targets=[binding]))
    new, state = execute(replay)
    assert state["status"] == "succeeded", state.get("error_code")
    assert not state.get("call_budget") and not pending_http
    assert state["artifact_scope"] == "diagnostic"
    assert replay.output(new)["documents"][0]["units"][0]["blocks"][0]["text"] == "审核要求：期限 4 天"
    captures = state["nodes"][1]["attempts"][0]["captures"]
    evidence = next(replay.store.read_json(c["ref"]) for c in captures if c["name"] == "tender-ocr-replay-source")
    assert evidence["origin"] == binding["origin"] and evidence["new_fee_reservations"] == 0
    assert evidence["raw_response_ref"]["sha256"] == binding["origin"]["raw_response_sha256"]
    assert (live.store.run_dir(old) / "state.json").read_bytes() == old_state
    assert replay.resume(new)["status"] == "succeeded" and not pending_http


@pytest.mark.parametrize(("patch", "code"), [("raw_hash", "OCR_REPLAY_RESPONSE_CAPTURE_INVALID"),
    ("trace", "OCR_REPLAY_CALL_TRACE_INVALID"), ("missing", "OCR_REPLAY_TARGET_NOT_BOUND"),
    ("formal", "OCR_REPLAY_DIAGNOSTIC_SCOPE_REQUIRED")])
def test_unapproved_or_changed_recording_never_falls_back(monkeypatch, tmp_path, patch, code):
    path = pdf(tmp_path / "scan.pdf")
    calls = stub(monkeypatch, json_bytes(payload(region("冻结文字"))))
    live = chain(tmp_path / "runtime", path, options())
    old, baseline = execute(live)
    assert baseline["status"] == "succeeded" and len(calls) == 1
    bindings = recorded_targets(live, old)
    if patch == "raw_hash":
        bindings[0]["origin"]["raw_response_sha256"] = "0" * 64
    elif patch == "trace":
        bindings[0]["origin"]["span_id"] = "1" * 16
    elif patch == "missing":
        bindings.clear()
    calls = no_http(monkeypatch)
    replay = chain(live.store.root, path, options(recorded_targets=bindings), diagnostic=patch != "formal")
    _, state = execute(replay)
    assert state["status"] == "failed" and state["error_code"] == code
    assert not state.get("call_budget") and not calls


@pytest.mark.parametrize("review", [[], [{"region_index": 1, "reason": "browser_chrome_icon",
                                         "normalized_boxes": [[200, 10, 250, 20]]}]])
def test_config_cannot_waive_captured_image_regions(monkeypatch, tmp_path, review):
    path = pdf(tmp_path / "scan.pdf")
    image_box = (200, 10, 250, 20)
    calls = stub(monkeypatch, json_bytes(payload(region("关键步骤 4", box=(10, 10, 150, 20)) + region("", "image", image_box))))
    live = chain(tmp_path / "runtime", path, options(live_targets=[target(path, required_text=["关键步骤4"])]))
    old, baseline = execute(live)
    assert baseline["error_code"] == "OCR_IMAGE_REGION_REVIEW_REQUIRED" and len(calls) == 1
    binding = recorded_targets(live, old)[0]
    binding["reviewed_image_regions"] = review
    calls = no_http(monkeypatch)
    replay = chain(live.store.root, path, options(recorded_targets=[binding]))
    _, state = execute(replay)
    assert state["status"] == "failed" and state["error_code"] == "OCR_CONFIG_INVALID"
    assert not state.get("call_budget") and not calls


def test_replayed_success_must_satisfy_current_witness(monkeypatch, tmp_path):
    path = pdf(tmp_path / "scan.pdf")
    calls = stub(monkeypatch, json_bytes(payload(region("要求 4 天"))))
    live = chain(tmp_path / "runtime", path, options(live_targets=[target(path, required_text=["4 天"])]))
    old, baseline = execute(live)
    assert baseline["status"] == "succeeded" and len(calls) == 1
    bindings = recorded_targets(live, old)
    bindings[0]["required_text"] = ["要求5天"]
    calls = no_http(monkeypatch)
    replay = chain(live.store.root, path, options(recorded_targets=bindings))
    _, state = execute(replay)
    assert state["status"] == "failed" and state["error_code"] == "OCR_REVIEWED_TEXT_MISSING"
    assert not state.get("call_budget") and not calls


def test_unresolved_image_does_not_prevent_reuse_of_independent_sibling(monkeypatch, tmp_path):
    path = tmp_path / "photos.docx"
    document = Document()
    paragraph = document.add_paragraph()
    for i in range(2):
        image = tmp_path / f"image-{i}.png"
        Image.new("RGB", (80, 30), (50, 100 * i, 75)).save(image)
        paragraph.add_run().add_picture(str(image))
    document.save(path)
    calls = []
    monkeypatch.setenv("COMPANY_BID_DEEPSEEK_API_KEY", KEY)

    def transport(body, media, secret, timeout):
        calls.append(body)
        text = region("partial") + region("", "image", (10, 10, 20, 20)) if len(calls) == 1 else region("independent")
        return 200, {}, json_bytes(payload(text))

    monkeypatch.setattr(official, "_transport", transport)
    live = chain(tmp_path / "runtime", path, options())
    old, baseline = execute(live)
    assert baseline["error_code"] == "OCR_IMAGE_REGION_REVIEW_REQUIRED" and len(calls) == 2
    bindings = recorded_targets(live, old)
    calls = no_http(monkeypatch)
    replay = chain(live.store.root, path, options(recorded_targets=bindings))
    _, state = execute(replay)
    assert state["status"] == "failed" and state["error_code"] == "OCR_IMAGE_REGION_REVIEW_REQUIRED"
    assert not state.get("call_budget") and not calls
    succeeded = [unit for unit in state["nodes"][1]["units"].values()
                 if unit["unit_id"].startswith("tender-ocr-") and unit["status"] == "succeeded"]
    assert len(succeeded) == 1 and succeeded[0]["unit_id"] == bindings[1]["origin"]["unit_id"]


def test_truncated_origin_cannot_receive_review_approval(monkeypatch, tmp_path):
    path = pdf(tmp_path / "scan.pdf")
    calls = stub(monkeypatch, json_bytes(payload(region("possible fragment"), "length")))
    live = chain(tmp_path / "runtime", path, options())
    old, baseline = execute(live)
    assert baseline["error_code"] == "OCR_OUTPUT_INCOMPLETE" and len(calls) == 1
    calls = no_http(monkeypatch)
    replay = chain(live.store.root, path, options(recorded_targets=recorded_targets(live, old)))
    _, state = execute(replay)
    assert state["status"] == "failed" and state["error_code"] == "OCR_REPLAY_SOURCE_UNIT_INVALID"
    assert not state.get("call_budget") and not calls


@pytest.mark.parametrize(("previous", "denied", "expected"), [
    ("ok", False, None),
    ("relocated", False, None),
    ("relocated_tampered", False, "OCR_REPLAY_SOURCE_INVALID"),
    ("relocated_wrong_owner", False, "OCR_REPLAY_SOURCE_FREEZE_INVALID"),
    ("relocated_wrong_project", False, "OCR_REPLAY_SOURCE_FREEZE_INVALID"),
    ("relocated_wrong_parent", False, "OCR_REPLAY_SOURCE_FREEZE_INVALID"),
    ("ok", True, "OCR_PURCHASE_ALREADY_RESERVED"),
    ("malformed", False, "OCR_MARKUP_INVALID"),
    ("image_only", False, "OCR_IMAGE_ONLY_UNCONFIRMED"),
    ("strict_malformed", False, "OCR_MARKUP_INVALID"),
    ("strict_missing_policy", False, "OCR_REPLAY_SOURCE_UNIT_INVALID"),
    ("strict_image_only", False, "OCR_NEW_CALL_IMAGE_ONLY_UNCONFIRMED"),
    ("strict_image_only_docx", False, "OCR_NEW_CALL_IMAGE_ONLY_UNCONFIRMED"),
    ("strict_image_only_docx_reviewed", False, None),
    ("strict_image_only_docx_review_wrong_source", False, "OCR_NEW_CALL_IMAGE_ONLY_UNCONFIRMED"),
    ("strict_image_only_missing_policy", False, "OCR_REPLAY_SOURCE_UNIT_INVALID"),
    ("strict_image_only_tampered", False, "OCR_REPLAY_SOURCE_INVALID"),
    ("tampered", False, "OCR_REPLAY_SOURCE_INVALID"),
])
def test_platform_reuse_authenticates_purchase_without_dispatch(monkeypatch, tmp_path, previous, denied, expected):
    if "_docx" in previous:
        image = tmp_path / "small-image.png"
        Image.new("RGB", (40, 40), "red").save(image)
        document = Document()
        paragraph = document.add_paragraph("The nearby native text does not establish the role of this image.")
        paragraph.add_run().add_picture(str(image))
        path = tmp_path / "source.docx"
        document.save(path)
    else:
        path = pdf(tmp_path / "scan.pdf")
    project_id = uuid4().hex
    strict = previous.startswith("strict_")
    image_only = "image_only" in previous
    malformed = strict and not image_only or previous == "malformed"
    response_text = "<｜ref｜>" if malformed else region("", "image") if image_only else region("冻结文字")
    calls = stub(monkeypatch, json_bytes(payload(response_text)))
    live = chain(tmp_path / "store", path, options(stop_on_new_call_failure=strict), diagnostic=False, platform=True)
    old, state = execute(live, project_id)
    assert len(calls) == 1
    if image_only:
        origin_error = "OCR_NEW_CALL_IMAGE_ONLY_UNCONFIRMED" if strict else "OCR_IMAGE_ONLY_UNCONFIRMED"
    elif malformed:
        origin_error = "OCR_NEW_CALL_MARKUP_INVALID" if strict else "OCR_MARKUP_INVALID"
    else:
        origin_error = None
    assert state.get("error_code") == origin_error
    root = live.store.run_dir(old)
    journal = root / "attempts" / "1"
    journal.mkdir(parents=True)
    for name in ("events.jsonl", "spans.jsonl"):
        (journal / name).write_bytes((root / name).read_bytes())
    if previous.endswith("_missing_policy"):
        state["execution_config"]["ocr"]["stop_on_new_call_failure"] = False
        state["config_hash"] = digest(state["execution_config"])
    sealed = live.store.put_json(old, "executor-state", state)
    binding = recorded_targets(live, old)[0]["origin"]
    if previous.endswith("tampered") and not previous.startswith("relocated"):
        captures = state["nodes"][1]["attempts"][0]["captures"]
        response = next(live.store.read_json(item["ref"]) for item in captures
                        if item["name"] == "response-" + binding["call_id"])
        raw = live.store.resolve(response["raw_response_ref"]["path"])
        raw.write_bytes(raw.read_bytes() + b"x")
    active = live.store.root
    if previous.startswith("relocated"):
        active = copytree(live.store.root, tmp_path / "restored")
        n0 = live.store.read_json(state["nodes"][0]["output_ref"])["data"]
        source_ref, = n0["source_artifacts"]
        live.store.resolve(source_ref["path"]).unlink()
        if previous == "relocated_tampered":
            (active / source_ref["path"]).write_bytes(b"x" * source_ref["size_bytes"])
    lookup = registered_ocr_origin(sealed, 1, state, project_id)
    registration, freeze = lookup[2]
    if previous == "relocated_wrong_owner":
        freeze["artifact_run_id"] = uuid4().hex
    if previous == "relocated_wrong_project":
        registration["project_id"] = uuid4().hex
    if previous == "relocated_wrong_parent":
        registration["parent_run_id"] = uuid4().hex

    class ReplayStore(SnapshotStore):
        claim = SimpleNamespace(project_id=project_id)
        replay_tender_ocr = staticmethod(authenticate_platform_tender_ocr)

        def read_purchase_state(self, run_id):
            return self._load_snapshot(run_id, self.db.state_ref(run_id))

    class OriginLookup:
        def tender_ocr_origin(self, claim, run_id, call_id):
            assert (claim, run_id, call_id) == (ReplayStore.claim, old, binding["call_id"])
            return None if denied else lookup

        def state_ref(self, run_id):
            assert run_id == old
            return sealed

    pending_http = no_http(monkeypatch)
    reader_config = None
    if previous in {"strict_image_only_docx_reviewed", "strict_image_only_docx_review_wrong_source"}:
        src = source(path)
        locator = "word/document.xml/body/block[0]/image[0]"
        sha = src["sha256"] if previous.endswith("_reviewed") else "0" * 64
        reason = "Independently reviewed this exact solid color logo. It contains no writing, stamp or signature."
        reader_config = {"ignored_objects": {f"{sha}::{src['source_id']}::{locator}": reason}}
    replay = chain(active, path, options(), diagnostic=False, platform=True, reader_config=reader_config)
    replay.store = ReplayStore(active, OriginLookup())
    new, result = execute(replay, project_id)
    assert new != old and result.get("error_code") == expected
    assert not pending_http and not result.get("call_budget")
    assert result.get("artifact_scope", "standard") == "standard"
    if previous == "strict_image_only_docx_reviewed":
        unit, = replay.output(new)["documents"][0]["units"]
        assert unit["coverage"]["status"] == "read" and not unit["coverage"]["unread_objects"]
        assert unit["coverage"]["ignored_objects"] == [{"locator": locator, "reason": reason}]
        assert {block["kind"] for block in unit["blocks"]} == {"paragraph", "image"}
        assert live.store.read_json(sealed)["error_code"] == origin_error
    elif expected is None:
        assert replay.output(new)["documents"][0]["units"][0]["blocks"][0]["text"] == "冻结文字"
    if previous in {"strict_malformed", "strict_image_only", "strict_image_only_docx"}:
        captures = result["nodes"][1]["attempts"][0]["captures"]
        provenance = next(replay.store.read_json(item["ref"]) for item in captures
                          if item["name"] == "tender-ocr-replay-source")
        assert provenance["historical_unit_error_code"] == origin_error
        provider_error = "OCR_IMAGE_ONLY_UNCONFIRMED" if image_only else "MATERIAL_OCR_MARKUP_INVALID"
        assert provenance["historical_error_code"] == provider_error
        assert provenance["new_fee_reservations"] == 0
        validation = next(replay.store.read_json(item["ref"]) for item in captures
                          if item["name"] == "tender-ocr-replay-validation")
        assert validation["status"] == "failed" and validation["error_code"] == expected


def test_platform_first_fresh_local_ocr_failure_stops_later_dispatch(monkeypatch, tmp_path):
    path = tmp_path / "two-local-images.docx"
    document = Document()
    for i in (0, 1):
        image = tmp_path / f"local-{i}.png"
        Image.new("RGB", (80, 30), (70, 50 * i, 60)).save(image)
        document.add_paragraph("独立原生文字").add_run().add_picture(str(image))
    document.save(path)
    calls = stub(monkeypatch, json_bytes(payload("<｜ref｜>")))
    ex = chain(tmp_path / "store", path, options(stop_on_new_call_failure=True),
               diagnostic=False, platform=True)
    _, state = execute(ex)
    assert state["status"] == "failed" and state["error_code"] == "OCR_NEW_CALL_MARKUP_INVALID"
    assert len(calls) == len(state["call_budget"]["reservations"]) == 1


def test_platform_claim_store_scopes_ocr_purchases_per_project(monkeypatch, tmp_path):
    from company_bid.platform.engine import _PlatformClaimStore
    from company_bid.platform.store import LeaseGuard
    from company_bid.storage import ArtifactIntegrityError

    path = pdf(tmp_path / "scan.pdf")
    store_root = tmp_path / "store"
    calls = stub(monkeypatch, json_bytes(payload(region("跨项目冻结文字"))))

    class FakePlatformDB:
        def __init__(self):
            self.runs = {}
            self.projects = {}
            self.ocr_calls = {}

        def state_ref(self, run_id):
            return self.runs[run_id]

        def checkpoint(self, claim, ref, state):
            self.runs[claim.run_id] = ref
            self.projects[claim.run_id] = claim.project_id

        def finish(self, claim, ref, state, results):
            self.checkpoint(claim, ref, state)
            for row in state.get("call_budget", {}).get("reservations", []):
                if row.get("node_key") == "N1":
                    self.ocr_calls[(claim.project_id, claim.run_id, row["call_id"])] = registered_ocr_origin(
                        ref, claim.fencing_token, state, claim.project_id)

        def fail(self, claim, error_code, *, state_ref=None, state=None):
            if state_ref is not None:
                self.checkpoint(claim, state_ref, state)

        def tender_ocr_origin(self, claim, run_id, call_id):
            return self.ocr_calls.get((claim.project_id, run_id, call_id))

    db = FakePlatformDB()

    def run_in_project(project_id):
        ex = chain(store_root, path, options(), diagnostic=False, platform=True)
        run_id = ex.create_run({"project_id": project_id})
        initial = ex.store.read_state(run_id)
        sealed = ex.store.put_json(run_id, "executor-state", initial)
        db.runs[run_id] = sealed
        db.projects[run_id] = project_id
        claim = SimpleNamespace(project_id=project_id, run_id=run_id, job_id=uuid4().hex,
                                fencing_token=1, state_ref=sealed)
        claim_store = _PlatformClaimStore(store_root, db, claim, LeaseGuard())
        # _results expects 3 DOCX files on finish; override for this N0->N1 test chain.
        claim_store._results = lambda state: {}
        ex.store = claim_store
        state = ex.execute(run_id)
        return run_id, state, claim_store

    project_a, project_b = uuid4().hex, uuid4().hex

    # Project A run 1 dispatches once and writes strictly under ocr-purchases/<project_a>/.
    run_a1, state_a1, _ = run_in_project(project_a)
    assert state_a1["status"] == "succeeded" and len(calls) == 1
    assert not list((store_root / "ocr-purchases").glob("*.json"))
    a_pointers = list((store_root / "ocr-purchases" / project_a).glob("*.json"))
    assert len(a_pointers) == 1

    # Project A run 2 reuses project A's purchase with zero new HTTP calls.
    run_a2, state_a2, _ = run_in_project(project_a)
    assert run_a2 != run_a1 and state_a2["status"] == "succeeded" and len(calls) == 1
    assert not state_a2.get("call_budget")

    # Project B uploading the same PDF must NOT collide with project A's lock.
    run_b1, state_b1, _ = run_in_project(project_b)
    assert state_b1["status"] == "succeeded" and len(calls) == 2
    b_pointers = list((store_root / "ocr-purchases" / project_b).glob("*.json"))
    assert len(b_pointers) == 1 and b_pointers[0].name == a_pointers[0].name

    # Project B run 2 reuses project B's own purchase with zero new HTTP calls.
    run_b2, state_b2, _ = run_in_project(project_b)
    assert run_b2 != run_b1 and state_b2["status"] == "succeeded" and len(calls) == 2
    assert not state_b2.get("call_budget")

    # Invalid project_id is rejected before touching disk.
    bad_claim = SimpleNamespace(project_id="../escape", run_id=uuid4().hex, job_id=uuid4().hex,
                                fencing_token=1, state_ref=None)
    bad_store = _PlatformClaimStore(store_root, db, bad_claim, LeaseGuard())
    with pytest.raises(ArtifactIntegrityError):
        bad_store.resolve("ocr-purchases/" + "a" * 64 + ".json")
