"""What the fake server offers, which must pass unchanged, and a secret in Codex's own errors, which must not pass."""
SECRET = "synthetic-secret"
TOOLS = [
    {"name": "alpha", "title": "Alpha", "description": "First", "inputSchema": {"type": "object"},
     "outputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}, "_meta": {"k": 1}},
    {"name": "zeta", "inputSchema": {"type": "object", "x-extra": [1]}},
]
RESULTS = {
    "rich": {"content": [{"type": "text", "text": "h\u00e9\u2028"},
                         {"type": "image", "data": "AAAA", "mimeType": "image/png"}],
             "structuredContent": {"n": 1.0}, "_meta": {"m": 1}},
    "fails": {"content": [{"type": "text", "text": "no"}], "isError": True},
}
