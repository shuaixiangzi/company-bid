"""Freeze a separate tender and allowed public company evidence for a blind run."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from company_bid.intake import IntakeManifest
from company_bid.provider import ProviderFailure
from docx import Document

if __package__:
    from .knowledge import tender_ocr_by_source, verify_tender_pdf
else:
    from knowledge import tender_ocr_by_source, verify_tender_pdf


REPO = Path(__file__).resolve().parents[2]


def sha256(value):
    if not re.fullmatch(r"[a-fA-F0-9]{64}", value):
        raise argparse.ArgumentTypeError("SHA-256 must contain exactly 64 hex digits")
    return value.lower()


def checksum(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def verified(path, expected):
    path = Path(path).resolve(strict=True)
    if not path.is_file() or checksum(path) != expected:
        raise ValueError("An explicitly selected source did not match its SHA-256.")
    return path


def read_binding(binding):
    return json.loads(verified(binding["path"], binding["sha256"]).read_text("utf-8-sig"))


def receipt_path(path, company):
    if path is None or not company.get("source_receipt_sha256"):
        raise ValueError("Source-based exclusion requires a hash-bound company origin receipt.")
    return verified(path, company["source_receipt_sha256"])


def select_company(args, company):
    if company["schema_version"] != 1:
        raise ValueError("Unknown company snapshot schema.")
    source_patterns = [token.casefold() for token in args.exclude_company_origin_contains]
    origin_by_id = {}
    if source_patterns:
        origin = json.loads(receipt_path(args.company_origin_receipt, company).read_text("utf-8-sig"))
        origin_by_id = {item["source_id"]: item for item in origin["materials"]}
    images = []
    excluded = Counter()
    for evidence in company["evidence"]:
        if evidence["sha256"] in args.exclude_company_image_sha256:
            excluded["image_sha256"] += 1
            continue
        if source_patterns:
            origin = origin_by_id[evidence["source_id"]]
            if origin["sha256"] != evidence["sha256"]:
                raise ValueError("Origin receipt does not match a company image.")
            fields = [origin[key] for key in ("curated_asset", "curated_origin_key", "source_provenance")]
            haystack = json.dumps(fields, ensure_ascii=False).casefold()
            if any(pattern in haystack for pattern in source_patterns):
                excluded["origin"] += 1
                continue
        verified(evidence["path"], evidence["sha256"])
        images.append(evidence)

    ids = {row["evidence_id"] for row in images}
    hashes = {row["sha256"] for row in images}
    groups = []
    for group in company["groups"]:
        kept = [key for key in group["evidence_ids"] if key in ids]
        if kept:
            head = next(row for row in images if row["evidence_id"] == kept[0])
            groups.append({**group, "title": head["title"], "evidence_ids": kept})
    approved_facts = {row["fact_id"]: row for row in read_binding(company["facts"])
                      if row.get("status") in {"verified_company_profile", "verified_company_original"} and row.get("source_refs")}
    fact_sources = set(args.public_fact_source_id)
    facts = [row for row in approved_facts.values() if set(row["source_refs"]).issubset(fact_sources)]
    rows_by_id = {row["evidence_id"]: row for row in images}
    for fact_id, evidence_id in args.reviewed_fact_binding:
        fact = approved_facts[fact_id]
        source = rows_by_id[evidence_id]
        facts.append({**{key: fact[key] for key in ("fact_id", "label", "value")},
                      "source_refs": [source["source_id"]], "source_sha256": source["sha256"],
                      "evidence_id": evidence_id, "status": "verified_company_original"})
    if len(facts) != len({row["fact_id"] for row in facts}):
        raise ValueError("The public company facts selection contains duplicate entries.")
    ocr = [row for row in (read_binding(company["ocr"]) if company.get("ocr") else [])
           if "page" not in row and row["source_sha256"] == row["image_sha256"] and row["source_sha256"] in hashes]
    return images, groups, facts, ocr, dict(excluded)


def encode(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def project_decisions(raw, tender_sha256):
    supplied = json.loads(raw.decode("utf-8-sig"))
    allowed = tender_sha256 if isinstance(tender_sha256, (set, frozenset, list, tuple)) else (tender_sha256,)
    bound_sha = supplied.get("tender_sha256")
    if not isinstance(bound_sha, str) or bound_sha not in allowed:
        raise ValueError("Project decisions refer to a different procurement original.")
    decisions = supplied.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        raise ValueError("Supply at least one explicit project decision.")
    source_id = "project-decisions-" + hashlib.sha256(raw).hexdigest()[:24]
    approved = []
    seen = set()
    for row in decisions:
        if not isinstance(row, dict):
            raise ValueError("Invalid project decision.")
        key, statement = row.get("id"), row.get("statement")
        if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", key)
                or key in seen or not isinstance(statement, str) or not statement.strip()):
            raise ValueError("A project decision requires a unique ID and statement.")
        seen.add(key)
        approved.append({"authorization_id":key, "statement":statement, "source_refs":[source_id],
                         "tender_sha256":bound_sha, "status":"verified_project_authorization"})
    return source_id, approved


def standard_intake(args, tender, images, groups, facts):
    template = json.loads(verified(args.company_intake, args.company_intake_sha256).read_text("utf-8-sig"))
    old_sources = {item["source_id"]: item for item in template["sources"]}
    source_ids = {row["source_id"] for row in images}
    fact_refs = {ref for fact in facts for ref in fact["source_refs"]}
    company_refs = [row["source_id"] for row in images if row["category"] == "business_license"]
    if not company_refs:
        company_refs = sorted(fact_refs)
    if not company_refs:
        raise ValueError("The fixed company requires an available public origins reference.")

    sources = [{**{key: tender_row[key] for key in ("source_id", "title", "path", "sha256")},
                "locator": "原件", "kind": "tender", "provenance": "original", "synthetic": False}
               for tender_row in tender]
    source_roles = {row["source_id"]: "tender" for row in sources}
    for row in images:
        original = old_sources[row["source_id"]]
        if original["kind"] != "company_material" or original["sha256"] != row["sha256"] or original["synthetic"]:
            raise ValueError("Company material sources differ between the two inputs.")
        sources.append({**original, "path": row["path"]})
        source_roles[row["source_id"]] = template["source_roles"][row["source_id"]]
    for source_id in sorted(fact_refs - source_ids):
        source = old_sources[source_id]
        verified(source["path"], source["sha256"])
        sources.append(source)
        source_roles[source_id] = template["source_roles"][source_id]

    attachment_by_source = {item["source_refs"][0]: item for item in template["attachments"]}
    images_by_id = {row["evidence_id"]: row for row in images}
    attachments = []
    for group in groups:
        candidates = [images_by_id[key] for key in group["evidence_ids"] if images_by_id[key]["source_id"] in attachment_by_source]
        for index, row in enumerate(candidates, 1):
            original = attachment_by_source[row["source_id"]]
            if original["sha256"] != row["sha256"] or original["section_id"] != "unassigned" or original["requirement_refs"] != ["unassigned"]:
                raise ValueError("Company candidate attachment contains prior bid assignments.")
            attachments.append({**original, "path": row["path"], "bundle_id": group["group_id"], "page_index": index,
                                "page_count": len(candidates)})
    style = {**template["style"], "reference_source_refs": []}
    project = {"project_id": args.project_id, "name": args.project_name, "source_refs": [tender[0]["source_id"]]}
    company = {**template["company"], "source_refs": company_refs}
    intake = IntakeManifest.model_validate({"schema_version": "chain.intake.v1", "project": project, "company": company,
        "sources": sources, "source_roles": source_roles,
        "facts": [{field: fact[field] for field in ("fact_id", "label", "value", "source_refs")} for fact in facts],
        "attachments": attachments, "style": style, "synthetic": False,
        "preparation_note": "闭卷原始输入。部门公共资料按来源哈希筛选，证明待选择；未预设本标报价、人选、资格或章位。"})
    return intake.model_dump(mode="json"), company


def build(args):
    target = args.output.resolve()
    if not target.is_relative_to((REPO / ".local").resolve()) or target.exists():
        raise ValueError("Supply a new output directory inside this repository's .local.")
    pdf = verified(args.pdf, args.pdf_sha256)
    if pdf.suffix.casefold() != ".pdf":
        raise ValueError("The selected primary input must be a PDF.")
    company = json.loads(args.company_manifest.read_text("utf-8-sig"))
    if company["pdf"]["sha256"] == args.pdf_sha256:
        raise ValueError("Use a different official tender for the blind snapshot.")
    evidence, groups, facts, ocr, excluded = select_company(args, company)
    source_id = "tender-" + args.pdf_sha256[:24]
    pdf_row = {"source_id": source_id, "title": pdf.name, "path": str(pdf), "sha256": args.pdf_sha256}
    if bool(args.tender_ocr) != bool(args.tender_ocr_sha256):
        raise ValueError("Tender OCR requires a certified records file and its SHA-256.")
    tender_ocr = (read_binding({"path": args.tender_ocr, "sha256": args.tender_ocr_sha256})
                  if args.tender_ocr else [])
    scan_pages = tender_ocr_by_source(tender_ocr, {source_id: pdf_row})[source_id]
    readings = verify_tender_pdf(pdf_row, pdf.read_bytes(), scan_pages)
    pages = len(readings)
    native_pages = sum(bool(text.strip()) for text in readings)
    if not native_pages and not scan_pages:
        raise ValueError("No native text or certified official OCR was readable.")

    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix="tender-freeze-") as work:
        temp = Path(work)
        stage = temp / "snapshot"
        stage.mkdir()
        docx_rows = []
        child_digests = set(args.embedded_docx_sha256)
        if child_digests:
            from company_bid.platform.pdf_embedded import embedded_files
            received = embedded_files(pdf, parent_sha256=args.pdf_sha256, max_bytes=30_000_000,
                                      temporary_root=temp, include_content=child_digests)
            children = {item.sha256: item for item in received if item.format == "docx" and item.content is not None}
            if not child_digests.issubset(children):
                raise ValueError("A requested official embedded DOCX stream could not be verified.")
            for digest in sorted(child_digests):
                item = children[digest]
                name = digest + ".docx"
                local = stage / name
                local.write_bytes(item.content)
                Document(local)
                docx_rows.append({"source_id": "tender-docx-" + digest[:24], "title": item.filename,
                                  "path": str(target / name), "sha256": digest, "parent_id": source_id})
        for filename, digest in args.official_docx:
            digest = sha256(digest)
            original = verified(filename, digest)
            if original.suffix.casefold() != ".docx" or digest in child_digests:
                raise ValueError("Select a unique official DOCX supplement.")
            Document(original)
            docx_rows.append({"source_id": "tender-docx-" + digest[:24], "title": original.name,
                              "path": str(original), "sha256": digest})
            child_digests.add(digest)

        def persist(name, value):
            blob = encode(value)
            (stage / name).write_bytes(blob)
            return {"path": str(target / name), "sha256": hashlib.sha256(blob).hexdigest()}

        additional = {}
        if scan_pages:
            additional["tender_ocr"] = persist("tender-ocr.private.local.json", tender_ocr)
        decisions = []
        if bool(args.project_decisions) != bool(args.project_decisions_sha256):
            raise ValueError("Project decisions require their original file and SHA-256.")
        if args.project_decisions:
            raw = verified(args.project_decisions, args.project_decisions_sha256).read_bytes()
            decision_source, decisions = project_decisions(raw, args.pdf_sha256)
            original = "project-decisions-original.private.local.json"
            (stage / original).write_bytes(raw)
            additional["authorization_source"] = {"source_id":decision_source, "path":str(target / original),
                                                   "sha256":hashlib.sha256(raw).hexdigest()}
            additional["authorizations"] = persist("project-authorizations.private.local.json", decisions)
        if args.company_intake:
            if not all((args.company_intake_sha256, args.project_id, args.project_name)):
                raise ValueError("The standard intake requires its company source SHA, project ID and project name.")
            cold, company_info = standard_intake(args, [pdf_row, *docx_rows], evidence, groups, facts)
            if decisions:
                cold["sources"].append({**additional["authorization_source"], "kind":"manual_input",
                                        "title":"本次项目的明确办理决定", "locator":"decisions",
                                        "provenance":"user_authorized_fact", "synthetic":False})
                cold["source_roles"][decision_source] = "project_supplement"
                cold["facts"].extend({"fact_id":"project-decision-" + row["authorization_id"],
                                      "label":"本次项目明确决定", "value":row["statement"],
                                      "source_refs":row["source_refs"]} for row in decisions)
                cold = IntakeManifest.model_validate(cold).model_dump(mode="json")
            standard = persist("standard-intake.private.local.json", cold)
            additional["company"] = company_info
        manifest = persist("manifest.private.local.json", {
            "schema_version": 1, "pdf": pdf_row, "docx": docx_rows, "groups": groups, "evidence": evidence,
            "facts": persist("facts.private.local.json", facts), "ocr": persist("company-ocr.private.local.json", ocr),
            "source_receipt_sha256": company.get("source_receipt_sha256"), **additional,
        })
        receipt = {"manifest_sha256": manifest["sha256"], "company_snapshot_sha256": checksum(args.company_manifest),
                   "tender_sha256": args.pdf_sha256, "physical_pdf_pages": pages, "pages_with_native_text": native_pages,
                   "pages_with_certified_ocr": len(scan_pages),
                   "official_docx": len(docx_rows), "company_groups": len(groups), "company_images": len(evidence),
                   "public_facts": len(facts), "company_ocr_existing": len(ocr), "excluded_company_images": excluded,
                   "explicit_project_decisions": len(decisions)}
        if args.company_intake:
            receipt.update(standard_intake_sha256=standard["sha256"], standard_attachment_pages=len(cold["attachments"]),
                           shared_originals_and_facts=True, cold_intake_has_no_prior_ocr=True,
                           internal_project_results_supplied=False)
        persist("freeze-receipt.private.local.json", receipt)
        stage.rename(target)
    print(json.dumps(receipt))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--pdf", type=Path, required=True)
    cli.add_argument("--pdf-sha256", type=sha256, required=True)
    cli.add_argument("--tender-ocr", type=Path, help="Certified official OCR records for scanned pages of this tender.")
    cli.add_argument("--tender-ocr-sha256", type=sha256)
    cli.add_argument("--embedded-docx-sha256", type=sha256, action="append", default=[])
    cli.add_argument("--official-docx", nargs=2, metavar=("PATH", "SHA256"), action="append", default=[])
    cli.add_argument("--company-manifest", type=Path, required=True)
    cli.add_argument("--company-intake", type=Path)
    cli.add_argument("--company-intake-sha256", type=sha256)
    cli.add_argument("--project-id")
    cli.add_argument("--project-name")
    cli.add_argument("--project-decisions", type=Path,
                     help="Optional company-supplied decisions JSON bound to this tender's SHA-256.")
    cli.add_argument("--project-decisions-sha256", type=sha256)
    cli.add_argument("--company-origin-receipt", type=Path)
    cli.add_argument("--exclude-company-origin-contains", action="append", default=[])
    cli.add_argument("--exclude-company-image-sha256", type=sha256, action="append", default=[])
    cli.add_argument("--public-fact-source-id", action="append", default=[])
    cli.add_argument("--reviewed-fact-binding", nargs=2, metavar=("FACT_ID", "EVIDENCE_ID"), action="append", default=[],
                     help="Admit a public fact the reviewer matched to the original evidence page.")
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    try:
        build(args)
    except (ValueError, OSError, KeyError, ProviderFailure) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
