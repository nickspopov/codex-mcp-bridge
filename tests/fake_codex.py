#!/usr/bin/env python3
"""Stands in for `codex app-server`. Each process appends its arguments and what it receives to $FAKE_LOG."""
import json
import os
import sys
import threading
import time

from fake_data import RESULTS, SECRET, TOOLS

MODE = os.environ.get("FAKE_MODE", "")
EXPIRED = {"content": [{"type": "text", "text": "Authentication required"}], "isError": True,
           "_meta": {"mcp/www_authenticate": ["Bearer"]}}
TIMEOUT = {"code": -32603, "message": f"tool call failed: timed out, header {SECRET}"}
ERRORS = {
    "rejected": {"code": -32602, "message": "bad", "data": {"q": 1}},
    "busy": {"code": -32000, "message": "rate limit"},
    "timeout": TIMEOUT,
    "error-then-die": TIMEOUT,
}
BROKEN_LINES = {"not-json": f"oops {SECRET}", "not-object": "[1]", "not-object-either": '["method"]',
                 "unknown-id": '{"id": 77, "result": {}}'}
lock = threading.Lock()
answered = threading.Event()
looked = []


def note(value):
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps(value) + "\n")


def send(message):
    with lock:
        print(json.dumps(message), flush=True)


def call(request_id, tool):
    if tool == "die":
        os._exit(1)
    if tool == "slow":
        time.sleep(1)
    if tool == "asks":
        send({"id": 900, "method": "mcpServer/elicitation/request", "params": {}})
        send({"id": 901, "method": "item/tool/call", "params": {}})
        answered.wait(5)
    if tool in BROKEN_LINES:
        with lock:
            print(BROKEN_LINES[tool], flush=True)
    elif tool in ERRORS:
        send({"id": request_id, "error": ERRORS[tool]})
        if tool == "error-then-die":
            os._exit(1)
    else:
        send({"id": request_id, "result": EXPIRED if tool == "expired" else RESULTS.get(tool, {"content": []})})


def status():
    row = {"name": "example", "authStatus": "oAuth", "runtimeStatus": "connected",
           "tools": {tool["name"]: tool for tool in reversed(TOOLS)}}
    if MODE == "signed-out":
        row |= {"authStatus": "notLoggedIn", "runtimeStatus": "authenticationRequired", "tools": {}}
    if MODE == "failed":
        row |= {"runtimeStatus": "failed", "tools": {}, "toolsError": f"no route, header {SECRET}"}
    if "features.apps=true" in sys.argv:
        if MODE == "signed-out":
            return {"data": []}
        row |= {"name": "codex_apps"}
        if not looked:
            looked.append(1)
            row |= {"runtimeStatus": "starting", "tools": {}}
    return {"data": [{"name": "other", "tools": {}}, row]}


note({"pid": os.getpid(), "args": sys.argv[1:]})
for line in sys.stdin:
    message = json.loads(line)
    note(message)
    method, request_id = message.get("method"), message.get("id")
    if MODE == method:  # this step fails
        send({"id": request_id, "error": {"code": -32600, "message": f"bad header {SECRET}"}})
    elif MODE == f"silent {method}":
        pass
    elif method == "initialize":
        send({"id": request_id, "result": {"userAgent": "codex-mcp-bridge/9.8.7 (Test)"}})
    elif method == "thread/start":
        send({"id": request_id, "result": {"thread": {"id": "t1"}}})
    elif method == "mcpServerStatus/list":
        send({"id": request_id, "result": status()})
    elif method == "mcpServer/tool/call":
        threading.Thread(target=call, args=(request_id, message["params"]["tool"])).start()
    elif request_id == 901:
        answered.set()
