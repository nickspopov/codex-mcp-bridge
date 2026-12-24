#!/usr/bin/env python3
"""Offer one MCP server from a Codex configuration to another MCP client, without a model turn.

Client <- MCP over stdio -> this bridge <- JSON-RPC over stdio -> `codex app-server` <-> MCP server
"""
import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import tomllib
from concurrent.futures import Future, wait
from contextlib import suppress
from pathlib import Path

VERSION = "0.1.0"
# 2025-03-26 is left out because it requires JSON-RPC batches.
PROTOCOLS = ["2024-11-05", "2025-06-18", "2025-11-25"]
# MCP clients often start servers without PATH.
USUAL_BIN_DIRS = ["~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin"]
SETUP_SECONDS = 60
OUTCOME_UNKNOWN = "The outcome of this call is unknown: do not repeat a change before you check it."
# JSON-RPC codes for a request that was refused, not carried out: invalid request, method, parameters.
REJECTED = (-32600, -32601, -32602)
APPS = "codex_apps"  # built into Codex: the apps of the account, not an entry of the configuration
INTERNAL_ERROR = -32603  # Codex uses it for its own problems, with details that may hold a secret


class BridgeError(Exception):
    """A problem in words that are safe to show to the client."""


class ConnectionProblem(BridgeError):
    """Codex runs, but has no usable connection to the MCP server."""


class RpcError(Exception):
    """A JSON-RPC error answer, kept as it came."""

    def __init__(self, error):
        super().__init__(error["message"])
        self.error, self.code = error, error["code"]


def log(text):
    with suppress(OSError, ValueError):  # the client may have closed stderr
        print(f"codex-mcp-bridge: {text}", file=sys.stderr, flush=True)


class AppServer:
    """One `codex app-server` process with one thread, which holds the MCP connection."""

    def __init__(self, home, server):
        self.home, self.server, self.version = home, server, "(unknown version)"
        self.pending, self.last_id, self.ended = {}, 0, False
        self.lock = threading.Lock()
        env = {"HOME": str(Path.home()), **os.environ, "CODEX_HOME": str(home)}
        env["PATH"] = os.pathsep.join([env.get("PATH", os.defpath), *map(os.path.expanduser, USUAL_BIN_DIRS)])
        others = ",".join(f"{json.dumps(name, ensure_ascii=False)}={{enabled=false}}"
                          for name in configured_servers(home, server) if name != server)
        # Without a reachable model provider this process cannot use a model at all.
        overrides = [f"features.apps={str(server == APPS).lower()}", "features.plugins=false", f"mcp_servers={{{others}}}",
                     'model_provider="none"',
                     'model_providers.none={name="none",base_url="http://127.0.0.1:9",supports_websockets=false}']
        command = ["codex", "app-server", *(arg for o in overrides for arg in ("-c", o))]
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, env=env, cwd=home)
        except OSError:
            raise BridgeError("The `codex` command could not be started. Install Codex, or set PATH in the "
                              "environment that your MCP client gives to this bridge.") from None
        threading.Thread(target=self.read, daemon=True).start()
        try:
            hello = self.setup("initialize", {"clientInfo": {"name": "codex-mcp-bridge", "version": VERSION},
                                              "capabilities": {"experimentalApi": True}})
            self.version = hello["userAgent"].split("/")[1].split()[0]
            self.send({"method": "initialized"})
            thread = self.setup("thread/start", {"cwd": str(home), "ephemeral": True, "environments": []})
            self.thread = thread["thread"]["id"]
            self.tools()
        except BaseException:
            self.close()
            raise
        log(f"started codex app-server {self.version}")

    def send(self, message):
        data = json.dumps(message).encode() + b"\n"
        # If the process has ended or was closed, read() fails the requests that wait.
        with suppress(BrokenPipeError, ValueError), self.lock:
            self.process.stdin.write(data)
            self.process.stdin.flush()

    def request(self, method, params):
        future = Future()
        with self.lock:
            if self.ended:
                raise BridgeError("codex app-server ended.")
            self.last_id += 1
            request_id = self.last_id
            self.pending[request_id] = future
        self.send({"id": request_id, "method": method, "params": params})
        return future.result()

    def setup(self, method, params):
        """Make a request that changes nothing. Codex must answer it in time."""
        deadline = self.kill_after(SETUP_SECONDS)
        try:
            return self.request(method, params)
        except (RpcError, BridgeError):
            raise BridgeError(f"Codex {self.version} failed at the step `{method}`. "
                              f"To see why, run: {codex_command(self.home, 'mcp', 'list')}") from None
        finally:
            deadline.cancel()

    def tools(self):
        """Return the server's tools by name, if Codex is connected to it."""
        end = time.monotonic() + SETUP_SECONDS
        while True:
            found = self.setup("mcpServerStatus/list", {
                "threadId": self.thread, "serverName": self.server, "detail": "toolsAndAuthOnly"})
            row = next((row for row in found["data"] if row["name"] == self.server), None)
            if row is None and self.server == APPS:  # Codex offers it only when signed in
                raise ConnectionProblem(self.login_needed())
            state = row["runtimeStatus"]
            if state != "starting" or time.monotonic() > end:
                break
            time.sleep(0.2)
        if state == "authenticationRequired":
            raise ConnectionProblem(self.login_needed())
        if state != "connected":
            raise ConnectionProblem(f"Codex has no connection to MCP server {self.server!r} ({state}). To check "
                                    f"its configuration, run: {codex_command(self.home, 'doctor')}")
        return row["tools"]

    def login_needed(self):
        login = ("login",) if self.server == APPS else ("mcp", "login", self.server)
        return f"Codex is not signed in to MCP server {self.server!r}. Run: {codex_command(self.home, *login)}"

    def read(self):
        try:
            for line in self.process.stdout:
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError
                if "method" in message:
                    if "id" in message:
                        self.refuse(message)
                    continue
                future = self.pending[message["id"]]
                if "error" in message:
                    future.set_exception(RpcError(message["error"]))
                else:
                    future.set_result(message["result"])
                del self.pending[message["id"]]
        except Exception as e:
            self.process.kill()
            log(f"stopped codex app-server: it sent a line that is not understood ({type(e).__name__})")
        finally:
            with self.lock:
                self.ended = True
            for future in self.pending.values():
                future.set_exception(BridgeError("codex app-server ended."))

    def refuse(self, message):
        log(f"refused {message['method']}")
        no = {"error": {"code": -32601, "message": "not supported"}}
        if message["method"] == "mcpServer/elicitation/request":
            no = {"result": {"action": "decline"}}
        self.send({"id": message["id"], **no})

    def retire(self):
        wait(list(self.pending.values()))
        self.close()

    def kill_after(self, seconds):
        timer = threading.Timer(seconds, self.process.kill)
        timer.daemon = True
        timer.start()
        return timer

    def close(self):
        deadline = self.kill_after(2)
        with suppress(BrokenPipeError):
            self.process.stdin.close()
        self.process.wait()
        deadline.cancel()


def codex_command(home, *args):
    return f"CODEX_HOME={shlex.quote(str(home))} codex {shlex.join(args)}"


def configured_servers(home, server):
    path = home / "config.toml"
    try:
        servers = tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers", {}) if path.exists() else {}
    except (OSError, ValueError):
        raise BridgeError(f"{path} cannot be read. To see why, run: {codex_command(home, 'mcp', 'list')}") from None
    if server not in servers and server != APPS:
        raise BridgeError(f"MCP server {server!r} is not in {path}. Configured: {', '.join(servers) or 'none'}.")
    return servers


class Bridge:
    def __init__(self, home, server):
        self.home, self.server = home, server
        self.app, self.app_lock = None, threading.Lock()
        self.open, self.out_lock = set(), threading.Lock()

    def running_app(self):
        with self.app_lock:
            if self.app is None or self.app.ended:
                self.app = AppServer(self.home, self.server)
            return self.app

    def replace(self, app):
        """Let the next call start afresh; Codex does not reconnect or notice a new login by itself."""
        with self.app_lock:
            if self.app is app:
                self.app = None
                threading.Thread(target=app.retire, daemon=True).start()

    def tools(self, app):
        try:
            return [tool for _, tool in sorted(app.tools().items())]
        except ConnectionProblem:
            self.replace(app)
            raise

    def call_tool(self, app, params):
        """Decide every end of a call that went to Codex. A call is never sent again."""
        try:
            result = app.request("mcpServer/tool/call", {
                "threadId": app.thread, "server": self.server,
                "tool": params["name"], "arguments": params.get("arguments", {})})
            if result.get("isError") and "mcp/www_authenticate" in (result.get("_meta") or {}):
                self.replace(app)
                result["content"].append({"type": "text", "text": app.login_needed()})
            return result
        except RpcError as e:
            if e.code in REJECTED:
                raise
            reason = (f"The MCP server answered with error {e.code}: {e}" if e.code != INTERNAL_ERROR
                      else "Codex gave no result: its tool timeout, a lost connection or an internal error.")
        except Exception:
            reason = "Codex ended or sent an answer that the bridge does not understand."
        text = f"{reason}\n{OUTCOME_UNKNOWN}"
        try:
            self.tools(app)
        except Exception as cause:
            text += f"\n{cause}" if isinstance(cause, ConnectionProblem) else ""
        raise BridgeError(text)

    def answer(self, request_id, **body):
        with self.out_lock:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, **body}) + "\n")
            sys.stdout.flush()

    def work(self, request_id, method, params):
        try:
            app = self.running_app()
            body = {"result": self.call_tool(app, params) if method == "tools/call" else {"tools": self.tools(app)}}
        except RpcError as e:
            body = {"error": e.error}
        except Exception as e:
            text = str(e) if isinstance(e, BridgeError) else f"The bridge failed ({type(e).__name__})."
            body = {"error": {"code": INTERNAL_ERROR, "message": text}}
            if method == "tools/call":  # many clients show the model a tool result, but not a protocol error
                body = {"result": {"content": [{"type": "text", "text": text}], "isError": True}}
        if request_id in self.open:  # else the client cancelled it
            self.open.discard(request_id)
            self.answer(request_id, **body)

    def receive(self, line):
        try:
            message = json.loads(line)
        except ValueError:
            return self.answer(None, error={"code": -32700, "message": "Parse error"})
        if not isinstance(message, dict):
            return self.answer(None, error={"code": -32600, "message": "Batches are not supported"})
        method, params, request_id = message.get("method"), message.get("params", {}), message.get("id")
        if request_id is None or method is None:
            if method == "notifications/cancelled" and isinstance(params, dict):
                cancelled = params.get("requestId")
                if isinstance(cancelled, (str, int)):
                    self.open.discard(cancelled)
        elif not isinstance(request_id, (str, int)):
            self.answer(None, error={"code": -32600, "message": "Invalid request ID"})
        elif not isinstance(params, dict) or (method == "tools/call" and not isinstance(params.get("name"), str)):
            self.answer(request_id, error={"code": -32602, "message": "Invalid params"})
        elif request_id in self.open:
            self.answer(request_id, error={"code": -32600, "message": "This request ID is still in use"})
        elif method == "initialize":
            asked = str(params.get("protocolVersion"))
            version = max((v for v in PROTOCOLS if v <= asked), default=PROTOCOLS[0])
            self.answer(request_id, result={
                "protocolVersion": version, "capabilities": {"tools": {}},
                "serverInfo": {"name": "codex-mcp-bridge", "version": VERSION}})
        elif method == "ping":
            self.answer(request_id, result={})
        elif method in ("tools/list", "tools/call"):
            self.open.add(request_id)
            threading.Thread(target=self.work, args=(request_id, method, params), daemon=True).start()
        else:
            self.answer(request_id, error={"code": -32601, "message": f"Method not found: {method}"})


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--server", required=True, help="name of the MCP server in the Codex configuration")
    parser.add_argument("--codex-home", default="~/.config/codex-mcp-bridge", help="default: %(default)s")
    args = parser.parse_args()
    bridge = Bridge(Path(args.codex_home).expanduser().absolute(), args.server)
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: sys.exit(0))
    try:
        for line in sys.stdin.buffer:
            bridge.receive(line)
    finally:
        bridge.open.clear()  # nobody reads answers any more
        if bridge.app:
            bridge.app.close()


if __name__ == "__main__":
    main()
