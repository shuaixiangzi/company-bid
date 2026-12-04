"""Narrow, owner-bound stdio MCP server for the archive Harness session."""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import time

from .archive_assistant_provider import ArchiveAssistantError
from .archive_assistant_tool_schema import TOOLS
from .archive_assistant_tools import invoke_tool
from .archive_assistant_chat_store import ChatStore
from .db import Database, NotFound
from .library_m3 import Library
from .uploads import LibraryProblem


PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


class TurnLimit:
    """Check the host's short-lived turn grant before starting any archive tool."""

    def __init__(self, path):
        self.path = Path(path)
        self.turn_id = None
        self.count = 0

    def admit(self):
        try:
            grant = json.loads(self.path.read_bytes())
            limit = grant["max_tool_steps"]
            if (not re.fullmatch(r"[a-f0-9]{32}", grant["turn_id"]) or type(limit) is not int
                    or not 1 <= limit <= 12 or grant["deadline_ms"] <= time.time() * 1000):
                return False
        except (OSError, ValueError, KeyError, TypeError):
            return False
        if self.turn_id != grant["turn_id"]:
            self.turn_id, self.count = grant["turn_id"], 0
        self.count += 1
        return self.count <= limit


def dispatch(library, user_id, thread_id, method, params):
    if method == "initialize":
        version = params.get("protocolVersion")
        return {"protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
                "serverInfo": {"name": "archive", "version": "1.0"},
                "capabilities": {"tools": {"listChanged": False}}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{"name": name, "description": description, "inputSchema": model.model_json_schema()}
                          for name, (model, description) in TOOLS.items()]}
    if method != "tools/call":
        raise LookupError
    try:
        value = invoke_tool(library, user_id, thread_id, params["name"], params.get("arguments", {}))
        error = False
    except (ArchiveAssistantError, LibraryProblem) as exc:
        value = {"code": exc.code, "status": exc.status, "message": exc.message}
        error = True
    except NotFound:
        value, error = {"code": "not_found", "status": 404, "message": "资料不可用。"}, True
    except Exception:
        value, error = {"code": "archive_tool_failed", "message": "本次档案操作未完成。"}, True
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False, separators=(",", ":"))}],
            "isError": error}


def main():
    parser = argparse.ArgumentParser()
    for opt in ("--thread-id", "--user-id"):
        parser.add_argument(opt, required=True)
    args = parser.parse_args()
    if not all(re.fullmatch(r"[0-9a-f]{32}", value) for value in (args.thread_id, args.user_id)):
        parser.error("Invalid archive session identifier")
    library = Library(Database(os.environ["COMPANY_BID_M2_DSN"]), Path(os.environ["COMPANY_BID_M2_ROOT"]))
    ChatStore(library).thread(args.user_id, args.thread_id)
    limit = TurnLimit(os.environ["COMPANY_BID_ARCHIVE_WIRE_POLICY"])
    while line := sys.stdin.buffer.readline(1_048_577):
        if len(line) > 1_048_576:
            return
        request_id = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                raise ValueError
            if "id" not in request:
                continue
            request_id = request["id"]
            if request["method"] == "tools/call" and not limit.admit():
                result = {"isError": True, "content": [{"type": "text", "text": "当前轮次已结束或已达到工具调用上限。"}]}
            else:
                result = dispatch(library, args.user_id, args.thread_id, request["method"], request.get("params", {}))
            reply = {"result": result}
        except LookupError:
            reply = {"error": {"code": -32601, "message": "Unsupported method"}}
        except (TypeError, ValueError):
            reply = {"error": {"code": -32600, "message": "Invalid request"}}
        wire = json.dumps({"jsonrpc": "2.0", "id": request_id, **reply}, separators=(",", ":"))
        sys.stdout.buffer.write(wire.encode() + b"\n")
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
