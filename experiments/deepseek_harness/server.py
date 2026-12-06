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
        if data.get("type") == "table":
            start, end, total = data["rows_offset"], data["next_rows_offset"], data["total_rows"]
        else:
            start, end, total = data["text_offset"], data["next_text_offset"], data["text_length"]
        return {"source_id": data["source_id"], "block": data["block"], "start": start,
                "end": total if end is None else end, "total": total}
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def run(manifest, output, mode="semi-finished"):
    os.environ["DSH_BID_MANIFEST"]=str(manifest.resolve(strict=True))
    os.environ["DSH_BID_OUTPUT"]=str(output.resolve())
    os.environ["DSH_BID_PUBLISH_MODE"]="semi_finished" if mode == "semi-finished" else "legacy"
    output.mkdir(exist_ok=True,parents=True)
    import knowledge
    tools = {spec["name"]:(module,spec) for module in (knowledge,draft,preview) for spec in module.tool_specs()}
    passed_publishes = 0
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
                try:
                    if name not in tools:
                        raise ValueError("未知工具")
                    content=tools[name][0].call(name,args)
                    result={"content":content,"isError":False}
                    if name == "draft_publish":
                        passed_publishes += 1
                        publish_outcome = {"kind": "passed", "pass_index": passed_publishes}
                        if passed_publishes >= 2 and content and content[0].get("type") == "text":
                            try:
                                payload = json.loads(content[0]["text"])
                                if isinstance(payload, dict):
                                    payload["post_pass_notice"] = (
                                        f"本次会话已严格通过 {passed_publishes} 次发布；"
                                        "除非存在域错误或严重缺页，请勿继续重复润色发布，立即输出简短交付摘要结束。"
                                    )
                                    content = [{**content[0], "text": json.dumps(payload, ensure_ascii=False)}, *content[1:]]
                                    result = {"content": content, "isError": False}
                            except (TypeError, ValueError):
                                pass
                except Exception as exc:
                    # Do not disclose host paths in tool output.
                    message=str(exc)
                    known_error = type(exc) in (ValueError, KeyError, IndexError, TypeError, knowledge.EvidenceError,
                                                draft.GuardrailRejected)
                    safe=known_error and not any(x in message for x in (":\\",":/","Traceback"))
                    result={"isError":True,"content":[{"type":"text","text":message if safe else type(exc).__name__}]}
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
                audit={"time":time.time(),"id":request["id"],"tool":name,"arguments":args,
                       "ok":not result["isError"],"seconds":round(time.monotonic()-start,3),
                       "result_chars":[len(x.get("text",x.get("data",""))) for x in result["content"]],
                       "result_sha256":hashlib.sha256(json.dumps(result,ensure_ascii=False).encode()).hexdigest()}
                if publish_outcome is not None:
                    audit["publish_outcome"] = publish_outcome
                if name == "bid_tender_docx":
                    audit["docx_progress"] = _docx_progress_receipt(result["content"])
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
    args=cli.parse_args()
    if not args.manifest or not args.output:
        cli.error("provide manifest and output")
    run(args.manifest,args.output,mode=args.mode)
