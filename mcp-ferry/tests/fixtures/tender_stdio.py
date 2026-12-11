"""A local line-oriented MCP program with modern and legacy openings."""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

era = sys.argv[1]
modern = "2026-07-28"
legacy = "2025-11-25"
info = {"name": "stdio-fixture", "version": "1"}
tool_schema = {"type": "object", "properties": {"mode": {"type": "string"}, "port": {"type": "integer"}}}
tools = [
    {"name": "probe", "inputSchema": tool_schema, "annotations": {"readOnlyHint": True}},
    {"name": "execute_python", "inputSchema": tool_schema},
]


def emit(**fields):
    print(json.dumps(dict(fields, jsonrpc="2.0")), flush=True)


def result(id, **value):
    if era == "modern":
        value["resultType"] = "complete"
    emit(id=id, result=value)


listings = 0
for line in sys.stdin:
    message = json.loads(line)
    method = message["method"]
    if "id" not in message:
        continue
    id = message["id"]
    if method == "server/discover":
        if era == "modern":
            result(id, supportedVersions=[modern], capabilities={"tools": {}}, serverInfo=info)
        else:
            emit(id=id, error={"code": -32601, "message": "legacy server"})
    elif method == "initialize" and era == "legacy":
        result(id, protocolVersion=legacy, capabilities={"tools": {}}, serverInfo=info)
    elif method == "tools/list":
        listings += 1
        result(id, tools=tools, ttlMs=0, cacheScope="private")
    elif method == "tools/call":
        if era == "modern" and message["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] != modern:
            raise SystemExit("modern version missing")
        args = message["params"].get("arguments") or {}
        mode = args.get("mode")
        if mode == "crash":
            os._exit(9)
        if mode == "wait":
            child_code = (
                "import socket,sys,time; "
                "s=socket.socket(); s.bind(('127.0.0.1',int(sys.argv[1]))); s.listen(); time.sleep(90)"
            )
            subprocess.Popen([sys.executable, "-c", child_code, str(args["port"])],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(90)
        if mode == "slow":
            time.sleep(0.15)
        contents = json.dumps({"cwd": str(Path.cwd()), "pid": os.getpid(), "listings": listings,
                               "fixture": os.environ.get("FIXTURE_VALUE")})
        result(id, content=[{"type": "text", "text": contents}], isError=False)
    else:
        emit(id=id, error={"code": -32601, "message": "unexpected method"})
