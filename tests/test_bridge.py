import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import fake_data

HERE = Path(__file__).resolve().parent
CONFIG = """
[mcp_servers.example]
url = "https://mcp.example.com/mcp"
[mcp_servers.other]
command = "other"
[mcp_servers."with.dot"]
command = "other"
[mcp_servers."\U0001f600"]
command = "other"
"""


class BridgeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name) / "codex home"
        self.home.mkdir()
        (self.home / "config.toml").write_text(CONFIG, encoding="utf-8")
        self.script = HERE.parent / "codex-mcp-bridge.py"
        self.log = self.home / "fake.log"
        codex = self.home / "codex"
        codex.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{HERE / "fake_codex.py"}" "$@"\n')
        codex.chmod(0o755)

    def start(self, mode="", server="example"):
        self.bridge = subprocess.Popen(
            [sys.executable, self.script, "--server", server, "--codex-home", self.home],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={"PATH": str(self.home), "FAKE_LOG": str(self.log), "FAKE_MODE": mode})
        self.addCleanup(self.stop)
        guard = threading.Timer(10, self.bridge.kill)  # so a missing answer cannot block the test
        guard.start()
        self.addCleanup(guard.cancel)

    def stop(self):
        if self.bridge.poll() is None:
            self.bridge.communicate(timeout=10)

    def send(self, method, params=None, **more):
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}, **more}
        self.bridge.stdin.write(json.dumps(message) + "\n")
        self.bridge.stdin.flush()

    def receive(self):
        return json.loads(self.bridge.stdout.readline())

    def ask(self, method, params=None):
        self.send(method, params, id=1)
        return self.receive()

    def call(self, tool):
        return self.ask("tools/call", {"name": tool, "arguments": {"a": 1}})

    def text(self, answer):
        self.assertTrue(answer["result"]["isError"])
        return answer["result"]["content"][-1]["text"]

    def assert_unknown(self, answer):
        text = self.text(answer)
        self.assertIn("outcome of this call is unknown", text)
        self.assertNotIn("starting", text)
        self.assertNotIn(fake_data.SECRET, text)
        return text

    def logged(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_handshake_does_not_start_codex(self):
        self.start()
        for asked, given in (("2025-06-18", "2025-06-18"), ("2025-03-26", "2024-11-05"), ("2099-01-01", "2025-11-25")):
            result = self.ask("initialize", {"protocolVersion": asked})["result"]
            self.assertEqual(result["protocolVersion"], given)
            self.assertEqual(result["capabilities"], {"tools": {}})
        self.send("notifications/initialized")
        self.assertEqual(self.ask("ping"), {"jsonrpc": "2.0", "id": 1, "result": {}})
        self.assertEqual(self.ask("server/discover")["error"]["code"], -32601)
        self.bridge.stdin.write("not json\n")
        self.bridge.stdin.flush()
        self.assertEqual(self.receive()["error"]["code"], -32700)
        self.assertFalse(self.log.exists())

    def test_tools_and_results_pass_unchanged(self):
        self.start()
        self.assertEqual(self.ask("tools/list")["result"], {"tools": fake_data.TOOLS})
        for name, result in fake_data.RESULTS.items():
            self.assertEqual(self.call(name)["result"], result)

    def test_only_a_rejection_looks_like_not_done(self):
        self.start()
        self.assertEqual(self.call("rejected")["error"], {"code": -32602, "message": "bad", "data": {"q": 1}})
        self.assertIn("rate limit", self.assert_unknown(self.call("busy")))
        self.assertIn("tool timeout", self.assert_unknown(self.call("timeout")))
        self.assert_unknown(self.call("error-then-die"))

    def test_a_broken_line_ends_codex_and_the_next_call_works(self):
        self.start()
        for tool in ("not-json", "not-object", "not-object-either", "unknown-id"):
            self.assert_unknown(self.call(tool))
            self.assertNotIn("isError", self.call("rich")["result"])
        self.assertNotIn(fake_data.SECRET, self.bridge.communicate(timeout=10)[1])

    def test_a_closed_stderr_loses_no_answer(self):
        self.start()
        self.call("rich")
        self.bridge.stderr.close()
        self.assert_unknown(self.call("not-json"))
        self.assertNotIn("isError", self.call("rich")["result"])
        self.bridge.kill()
        self.bridge.wait()
        self.bridge.stdin.close()
        self.bridge.stdout.close()

    def test_codex_errors_stay_local(self):
        for mode in ("initialize", "thread/start", "mcpServerStatus/list", "failed"):
            self.start(mode)
            for answer in (self.text(self.call("rich")), self.ask("tools/list")["error"]["message"]):
                self.assertNotIn(fake_data.SECRET, answer)
                self.assertNotIn("unknown:", answer)  # nothing was sent
                self.assertIn(f"run: CODEX_HOME='{self.home}' codex", answer)
                self.assertIn("(failed)" if mode == "failed" else f"`{mode}`", answer)
            self.assertNotIn(fake_data.SECRET, self.bridge.communicate(timeout=10)[1])

    def test_a_silent_start_has_a_deadline(self):
        source = self.script.read_text()
        self.script = self.home / "bridge.py"
        self.script.write_text(source.replace("SETUP_SECONDS = 60", "SETUP_SECONDS = 0.5"))
        self.start("silent thread/start")
        self.assertIn("`thread/start`", self.text(self.call("rich")))

    def test_bad_requests_and_configuration_get_an_answer(self):
        self.start()
        for params in ([1], {"name": 5}):
            self.send("tools/call", params, id=1)
            self.assertEqual(self.receive()["error"]["code"], -32602)
        self.send("notifications/cancelled", {"requestId": []})
        self.send("ping", id=[])
        self.assertEqual(self.receive()["error"]["code"], -32600)
        (self.home / "config.toml").write_bytes(b"\xff")
        self.assertIn("cannot be read", self.text(self.call("rich")))

    def test_an_id_in_use_is_refused(self):
        self.start()
        self.send("tools/call", {"name": "slow"}, id=1)
        self.send("tools/call", {"name": "slow"}, id=1)
        self.assertEqual(self.receive()["error"]["code"], -32600)
        self.assertIn("result", self.receive())

    def test_starts_only_the_named_server_and_no_turn(self):
        self.start()
        self.call("rich")
        start, *messages = self.logged()
        self.assertIn('mcp_servers={"other"={enabled=false},"with.dot"={enabled=false},"\U0001f600"={enabled=false}}', start["args"])
        self.assertEqual([m["method"] for m in messages],
                         ["initialize", "initialized", "thread/start", "mcpServerStatus/list", "mcpServer/tool/call"])
        self.assertEqual(messages[-1]["params"],
                         {"threadId": "t1", "server": "example", "tool": "rich", "arguments": {"a": 1}})

    def test_calls_run_side_by_side_and_can_be_cancelled(self):
        self.start()
        self.call("rich")
        began = time.monotonic()
        for request_id in ("a", "b", "c"):
            self.send("tools/call", {"name": "slow"}, id=request_id)
        self.send("notifications/cancelled", {"requestId": "b"})
        self.assertEqual(self.ask("ping")["result"], {})
        self.assertLess(time.monotonic() - began, 0.9)
        self.assertEqual({self.receive()["id"], self.receive()["id"]}, {"a", "c"})
        self.assertLess(time.monotonic() - began, 1.9)
        self.assertEqual(self.ask("ping")["id"], 1)

    def test_questions_are_refused(self):
        self.start()
        self.call("asks")
        answers = {m["id"]: m for m in self.logged() if m.get("id") in (900, 901)}
        self.assertEqual(answers[900]["result"], {"action": "decline"})
        self.assertIn("error", answers[901])

    def test_death_fails_calls_in_flight_and_next_call_starts_again(self):
        self.start()
        self.call("rich")
        self.send("tools/call", {"name": "slow"}, id="s")
        self.send("tools/call", {"name": "die"}, id="d")
        for answer in (self.receive(), self.receive()):
            self.assert_unknown(answer)
        self.assertNotIn("isError", self.call("rich")["result"])
        logged = self.logged()
        self.assertEqual(sum("pid" in m for m in logged), 2)
        self.assertEqual(sum(m.get("params", {}).get("tool") == "slow" for m in logged), 1)

    def test_signed_out(self):
        self.start("signed-out")
        command = f"CODEX_HOME='{self.home}' codex mcp login example"
        self.assertTrue(self.text(self.call("rich")).endswith(command))
        self.assertTrue(self.ask("tools/list")["error"]["message"].endswith(command))
        self.assertEqual(sum("pid" in m for m in self.logged()), 2)

    def test_login_expires_during_a_call(self):
        self.start()
        answer = self.call("expired")
        self.assertEqual(answer["result"]["content"][0]["text"], "Authentication required")
        self.assertIn("codex mcp login example", self.text(answer))

    def test_account_apps_only_when_named(self):
        self.start(server="codex_apps")
        self.assertEqual(self.ask("tools/list")["result"], {"tools": fake_data.TOOLS})  # waited for the start
        self.assertNotIn("isError", self.call("rich")["result"])
        args = self.logged()[0]["args"]
        self.assertIn("features.apps=true", args)
        self.assertIn('"example"={enabled=false}', " ".join(args))
        self.stop()
        self.log.unlink()
        self.start()
        self.call("rich")
        self.assertIn("features.apps=false", self.logged()[0]["args"])

    def test_account_apps_signed_out(self):
        self.start("signed-out", server="codex_apps")
        self.assertTrue(self.text(self.call("rich")).endswith(f"CODEX_HOME='{self.home}' codex login"))

    def test_unknown_server(self):
        self.start(server="missing")
        self.assertIn("Configured: example, other, with.dot", self.ask("tools/list")["error"]["message"])

    def test_end_of_stdin_ends_codex(self):
        self.start()
        self.call("rich")
        self.send("tools/call", {"name": "slow"}, id="s")
        out, err = self.bridge.communicate(timeout=10)
        self.assertEqual((self.bridge.returncode, out), (0, ""))
        self.assertEqual(err, "codex-mcp-bridge: started codex app-server 9.8.7\n")
        with self.assertRaises(ProcessLookupError):
            os.kill(self.logged()[0]["pid"], 0)


if __name__ == "__main__":
    unittest.main()
