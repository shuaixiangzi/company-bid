"""Local stdio MCP endpoint for one frozen bid experiment."""
import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import draft
import preview


def _docx_progress_receipt(content):
    """Keep only resolved source and window coordinates from a DOCX response."""
    try:
        data = json.loads(content[0]["text"])
        if not isinstance(data, dict) or "source_id" not in data:
            return None
        if "items" in data:
            return {"source_id": data["source_id"], "start": data["offset"],
                    "end": data["offset"] + len(data["items"]), "total": data["total"]}
        if "blocks" in data:
            full_blocks = [
                entry["block"] for entry in data["blocks"]
                if isinstance(entry, dict) and entry.get("full") is True and type(entry.get("block")) is int
            ]
            return {
                "source_id": data["source_id"],
                "start_block": data["start_block"],
                "read_until_block": data["read_until_block"],
                "full_blocks": full_blocks,
                "total": data["block_count"],
            }
        if data.get("type") == "table":
            start, end, total = data["rows_offset"], data["next_rows_offset"], data["total_rows"]
        else:
            start, end, total = data["text_offset"], data["next_text_offset"], data["text_length"]
        return {"source_id": data["source_id"], "block": data["block"], "start": start,
                "end": total if end is None else end, "total": total}
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def _page_progress_receipt(content):
    """Keep only resolved physical page integers from a multi-page PDF response."""
    try:
        data = json.loads(content[0]["text"])
        if not isinstance(data, dict) or "pages" not in data:
            return None
        pages = [entry["page"] for entry in data["pages"] if isinstance(entry, dict) and type(entry.get("page")) is int]
        if not pages:
            return None
        return {
            "start_page": data["start_page"],
            "read_until_page": data["read_until_page"],
            "pages": pages,
        }
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def run(manifest, output, mode="semi-finished", write_scope="business_only"):
    os.environ["DSH_BID_MANIFEST"]=str(manifest.resolve(strict=True))
    os.environ["DSH_BID_OUTPUT"]=str(output.resolve())
    os.environ["DSH_BID_PUBLISH_MODE"]="semi_finished" if mode == "semi-finished" else "legacy"
    os.environ["DSH_BID_WRITE_SCOPE"]=write_scope if write_scope in ("business_only", "business_plus_tech_l1") else "business_only"
    output.mkdir(exist_ok=True,parents=True)
    import knowledge
    tools = {spec["name"]:(module,spec) for module in (knowledge,draft,preview) for spec in module.tool_specs()}
    passed_publishes = 0
    call_seq = 0
    for line in sys.stdin.buffer:
        request={}
        try:
            request=json.loads(line)
            if "id" not in request:
                continue
            method=request["method"]
            params=request.get("params",{})
            if method=="initialize":
                supported=("2025-11-25","2025-06-18","2025-03-26","2024-11-05")
                version=params.get("protocolVersion")
                result={"protocolVersion":version if version in supported else supported[0],
                        "capabilities":{"tools":{"listChanged":False}},
                        "serverInfo":{"name":"bid-workspace","version":"1.0"}}
            elif method=="ping":
                result={}
            elif method=="tools/list":
                result={"tools":[spec for _,spec in tools.values()]}
            elif method=="tools/call":
                name=params["name"]
                args=params.get("arguments",{})
                start=time.monotonic()
                publish_outcome = None
                raw_result = None
                try:
                    if name not in tools:
                        raise ValueError("未知工具")
                    content=tools[name][0].call(name,args)
                    raw_result={"content":content,"isError":False}
                    result=raw_result
                    if name == "draft_publish":
                        passed_publishes += 1
                        publish_outcome = {"kind": "passed", "pass_index": passed_publishes}
                        if passed_publishes >= 2 and content and content[0].get("type") == "text":
                            # Keep content[0] byte-identical to receipt.json so result_sha256 still binds cleanly.
                            notice = (
                                f"[post_pass_notice] 本次会话已严格通过 {passed_publishes} 次发布；"
                                "除非存在域错误或严重缺页，请勿继续重复润色发布，立即输出简短交付摘要结束。"
                            )
                            result = {"content": [*content, {"type": "text", "text": notice}], "isError": False}
                except Exception as exc:
                    # Do not disclose host paths in tool output.
                    message=str(exc)
                    known_error = type(exc) in (ValueError, KeyError, IndexError, TypeError, knowledge.EvidenceError,
                                                draft.GuardrailRejected)
                    safe=known_error and not any(x in message for x in (":\\",":/","Traceback"))
                    result={"isError":True,"content":[{"type":"text","text":message if safe else type(exc).__name__}]}
                    raw_result=result
                    if name == "draft_publish":
                        if isinstance(exc, draft.GuardrailRejected):
                            publish_outcome = {
                                "kind": "guardrail_rejected",
                                "review_id": exc.review_id,
                                "finding_signature": exc.signature,
                                "hard_count": exc.hard_count,
                                "soft_count": exc.soft_count,
                            }
                        elif not known_error:
                            publish_outcome = {"kind": "tool_error", "internal_error": True}
                        else:
                            publish_outcome = {"kind": "tool_error"}
                canonical_digest = hashlib.sha256(json.dumps(raw_result, ensure_ascii=False).encode()).hexdigest()
                wire_digest = (canonical_digest if result is raw_result
                               else hashlib.sha256(json.dumps(result, ensure_ascii=False).encode()).hexdigest())
                call_seq += 1
                image_bytes = sum(
                    len(x.get("data", "")) for x in raw_result["content"] if x.get("type") == "image"
                )
                audit={"time":time.time(),"call_seq":call_seq,"id":request["id"],"tool":name,"arguments":args,
                       "ok":not result["isError"],"seconds":round(time.monotonic()-start,3),
                       "result_chars":[len(x.get("text",x.get("data",""))) for x in raw_result["content"]],
                       "result_sha256":canonical_digest}
                if image_bytes:
                    audit["image_b64_bytes"] = image_bytes
                if result["isError"] and raw_result["content"]:
                    audit["error"] = str(raw_result["content"][0].get("text") or "")[:240]
                if wire_digest != canonical_digest:
                    audit["wire_result_sha256"] = wire_digest
                if publish_outcome is not None:
                    audit["publish_outcome"] = publish_outcome
                if name == "bid_tender_docx":
                    audit["docx_progress"] = _docx_progress_receipt(result["content"])
                elif name == "bid_tender_page":
                    if page_progress := _page_progress_receipt(result["content"]):
                        audit["page_progress"] = page_progress
                with (output/"tool-events.private.jsonl").open("a",encoding="utf-8") as log:
                    log.write(json.dumps(audit,ensure_ascii=False)+"\n")
            else:
                raise KeyError("Unsupported method")
            response={"jsonrpc":"2.0","id":request["id"],"result":result}
        except Exception:
            response={"jsonrpc":"2.0","id":request.get("id") if isinstance(request,dict) else None,
                      "error":{"code":-32600,"message":"Invalid or unsupported request"}}
        sys.stdout.buffer.write((json.dumps(response,ensure_ascii=False)+"\n").encode())
        sys.stdout.buffer.flush()


if __name__=="__main__":
    cli=argparse.ArgumentParser()
    cli.add_argument("--manifest",type=Path,default=os.environ.get("DSH_BID_MANIFEST"))
    cli.add_argument("--output",type=Path,default=os.environ.get("DSH_BID_OUTPUT"))
    cli.add_argument("--mode",choices=("semi-finished","legacy"),default="semi-finished")
    cli.add_argument("--write-scope",choices=("business_only","business_plus_tech_l1"),default="business_only")
    args=cli.parse_args()
    if not args.manifest or not args.output:
        cli.error("provide manifest and output")
    run(args.manifest,args.output,mode=args.mode,write_scope=args.write_scope)
