# codex-mcp-bridge

Use an MCP server that you have set up in Codex, with its login, from another MCP client. No model turn.

The bridge is a small local MCP server (stdio). It passes `tools/list` and `tools/call` to
`codex app-server`, which calls the MCP server. One bridge offers one server.

## Know this first

- Not affiliated with OpenAI.
- It depends on an **experimental** Codex interface. A new version of Codex can break it.
- The MCP server sees Codex as the client. Its terms and your organisation's approval still apply to you.
- **Nothing asks for confirmation.** Every tool that the server offers can be called, also those that
  change or delete data. Limit the tools in your MCP client.
- Codex stops waiting for a tool after `tool_timeout_sec` in its server configuration; the tool may still
  finish. The bridge has no time limit of its own for calls: your client decides how long it waits.
- A call that your client cancels, or leaves open when it closes, may still start or finish.
- Each step of the start has 60 seconds, also when Codex is configured to wait longer.
- Only tools are passed on: no resources, prompts, progress, server instructions or client metadata.
  Questions from the server are declined. New tools appear after a restart of the bridge.

## Requirements

Python 3.11 or later (see `python3 --version`; no packages) and the `codex` command. Tested with Codex 0.160.1 and Python 3.11
and 3.13 on macOS 27 (Apple silicon). Linux is not tested; Windows is not supported.

## Setup

The bridge has its own Codex home, so your normal Codex configuration stays as it is; Codex keeps its
state files there too. Clone this repository. In a terminal that you close afterwards, run this with your
own server name and URL in place of `example` and `https://mcp.example.com/mcp`:

```sh
export CODEX_HOME=~/.config/codex-mcp-bridge && mkdir -p "$CODEX_HOME"
codex mcp add example --url https://mcp.example.com/mcp
codex mcp login example    # not needed if the server has no login, or if "add" already signed you in
```

Check that it works, in the folder of the clone; the answer is one line with the tools (Ctrl-C ends it):

```sh
(echo '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'; cat) | python3 codex-mcp-bridge.py --server example
```

Then add it to your MCP client, with full paths (`command -v python3` shows yours). Many clients use this:

```json
{"mcpServers": {"example": {
  "command": "/path/to/python3",
  "args": ["/path/to/codex-mcp-bridge/codex-mcp-bridge.py", "--server", "example"]
}}}
```

### The apps of your account

`--server codex_apps` offers the apps that Codex has built in or that you connected to your account, all as
one server. The name is reserved for them. It needs no `codex mcp add`, only `codex login` with the same `CODEX_HOME`. These are many tools;
some publish, send or delete, and some start work that goes on without you. Turn off what you do not need.

`--codex-home DIR` selects another Codex home. The bridge looks for `codex` in `PATH` and in a few usual
places; if yours is elsewhere, set `PATH` in the `env` of your client's configuration.

## If something fails

The error of a tool call says what to do, for example the exact login command. Some clients hide errors
of `tools/list`: use the check above. When an error says that the outcome is unknown, check the result
before you repeat a change. The bridge itself never repeats a call.

Tests: `python3 -m unittest discover -s tests` (a stand-in for Codex, no network, no login).
Licence: [Apache 2.0](LICENSE).
