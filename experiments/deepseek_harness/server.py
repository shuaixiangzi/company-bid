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


def run(manifest, output, mode="semi-finished"):
    os.environ["DSH_BID_MANIFEST"]=str(manifest.resolve(strict=True))
    os.environ["DSH_BID_OUTPUT"]=str(output.resolve())
    os.environ["DSH_BID_PUBLISH_MODE"]="semi_finished" if mode == "semi-finished" else "legacy"
    output.mkdir(exist_ok=True,parents=True)
    import knowledge
    tools = {spec["name"]:(module,spec) for module in (knowledge,draft,preview) for spec in module.tool_specs()}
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
                        publish_outcome = {"kind": "passed"}
                except Exception as exc:
                    # Do not disclose host paths in tool output.
                    message=str(exc)
                    known_error = type(exc) in (ValueError, KeyError, IndexError, TypeError, knowledge.EvidenceError,
                                                draft.GuardrailRejected)
                    safe=known_error and not any(x in message for x in (":\\",":/","Traceback"))
                    result={"isError":True,"content":[{"type":"text","text":message if safe else type(exc).__name__}]}
                    if name == "draft_publish":
                        publish_outcome = ({"kind": "guardrail_rejected", "review_id": exc.review_id}
                                           if isinstance(exc, draft.GuardrailRejected) else {"kind": "tool_error"})
                audit={"time":time.time(),"id":request["id"],"tool":name,"arguments":args,
                       "ok":not result["isError"],"seconds":round(time.monotonic()-start,3),
                       "result_chars":[len(x.get("text",x.get("data",""))) for x in result["content"]],
                       "result_sha256":hashlib.sha256(json.dumps(result,ensure_ascii=False).encode()).hexdigest()}
                if publish_outcome is not None:
                    audit["publish_outcome"] = publish_outcome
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
