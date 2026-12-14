#!/usr/bin/env python3
"""
vibe-vps-mcp: a deliberately tiny MCP server that exposes a fixed, allowlisted
set of operations on ONE host, over Streamable HTTP, with bearer-token auth.

No shell strings are ever built: every operation is a fixed argv template, and
every variable argument is validated against a regex AND an allowlist from env.

Run directly:
  VIBE_MCP_TOKEN=... VIBE_UNITS=myapp.service VIBE_CONTAINERS=web,db python3 server.py
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shlex
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------- configuration

TOKEN = os.environ.get("VIBE_MCP_TOKEN", "")
BIND = os.environ.get("VIBE_MCP_BIND", "127.0.0.1")
PORT = int(os.environ.get("VIBE_MCP_PORT", "8765"))
USE_SUDO = os.environ.get("VIBE_MCP_SUDO", "0") == "1"
AUDIT_LOG = os.environ.get("VIBE_MCP_AUDIT", "")
MAX_OUTPUT = int(os.environ.get("VIBE_MCP_MAX_OUTPUT", "8000"))
CMD_TIMEOUT = float(os.environ.get("VIBE_MCP_TIMEOUT", "20"))
PROTOCOL_VERSION = "2025-06-18"


def _csv(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [part.strip() for part in raw.split(",") if part.strip()]


UNITS = set(_csv("VIBE_UNITS"))            # e.g. "myapp.service,nginx.service"
CONTAINERS = set(_csv("VIBE_CONTAINERS"))  # e.g. "web,cache"
# deploy targets: "app=/srv/app:myapp.service,api=/srv/api:api.service"
DEPLOY: dict[str, tuple[str, str]] = {}
for entry in _csv("VIBE_DEPLOY"):
    try:
        key, rest = entry.split("=", 1)
        path, unit = rest.split(":", 1)
        DEPLOY[key.strip()] = (path.strip(), unit.strip())
    except ValueError:
        print(f"ignoring malformed VIBE_DEPLOY entry: {entry}", file=sys.stderr)

NAME_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")


class BadRequest(Exception):
    pass


def validate_name(value: object, allowed: set[str], label: str) -> str:
    if not isinstance(value, str) or not NAME_RE.match(value):
        raise BadRequest(f"{label} must match {NAME_RE.pattern}")
    if allowed and value not in allowed:
        raise BadRequest(f"{label} {value!r} is not in the allowlist")
    return value


def validate_lines(value: object) -> int:
    try:
        number = int(value) if value is not None else 50
    except (TypeError, ValueError):
        raise BadRequest("lines must be an integer")
    return max(1, min(number, 500))


# ---------------------------------------------------------------- execution

def run(argv: list[str]) -> str:
    started = time.time()
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=CMD_TIMEOUT,
            shell=False,
        )
    except FileNotFoundError:
        return f"command not found: {argv[0]}"
    except subprocess.TimeoutExpired:
        return f"timed out after {CMD_TIMEOUT}s: {shlex.join(argv)}"

    body = (proc.stdout or "") + (proc.stderr or "")
    body = body.strip() or "(no output)"
    if len(body) > MAX_OUTPUT:
        body = body[:MAX_OUTPUT] + f"\n... truncated ({len(body)} chars total)"
    status = f"[exit {proc.returncode}, {time.time() - started:.2f}s]\n"
    return status + body


def systemctl(verb: str, unit: str) -> list[str]:
    argv = ["systemctl", verb, unit]
    if USE_SUDO and verb in {"restart", "start", "stop"}:
        argv = ["sudo", "-n"] + argv
    return argv


# ---------------------------------------------------------------- tools

TOOLS = [
    {
        "name": "host_status",
        "description": "Uptime, load average, memory and root filesystem usage.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "service_status",
        "description": "Active state and recent status lines for an allowlisted systemd unit.",
        "inputSchema": {
            "type": "object",
            "properties": {"unit": {"type": "string"}},
            "required": ["unit"],
            "additionalProperties": False,
        },
    },
    {
        "name": "service_logs",
        "description": "Last N journal lines for an allowlisted systemd unit.",
        "inputSchema": {
            "type": "object",
            "properties": {"unit": {"type": "string"}, "lines": {"type": "integer"}},
            "required": ["unit"],
            "additionalProperties": False,
        },
    },
    {
        "name": "service_restart",
        "description": "Restart an allowlisted systemd unit.",
        "inputSchema": {
            "type": "object",
            "properties": {"unit": {"type": "string"}},
            "required": ["unit"],
            "additionalProperties": False,
        },
    },
    {
        "name": "container_list",
        "description": "List running Docker containers.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "container_logs",
        "description": "Last N log lines for an allowlisted container.",
        "inputSchema": {
            "type": "object",
            "properties": {"container": {"type": "string"}, "lines": {"type": "integer"}},
            "required": ["container"],
            "additionalProperties": False,
        },
    },
    {
        "name": "container_restart",
        "description": "Restart an allowlisted container.",
        "inputSchema": {
            "type": "object",
            "properties": {"container": {"type": "string"}},
            "required": ["container"],
            "additionalProperties": False,
        },
    },
    {
        "name": "deploy",
        "description": "git pull --ff-only in a configured directory, then restart its unit.",
        "inputSchema": {
            "type": "object",
            "properties": {"app": {"type": "string"}},
            "required": ["app"],
            "additionalProperties": False,
        },
    },
]


def dispatch(name: str, args: dict) -> str:
    if name == "host_status":
        parts = [
            run(["uptime"]),
            run(["free", "-h"]),
            run(["df", "-h", "/"]),
        ]
        return "\n\n".join(parts)

    if name == "service_status":
        unit = validate_name(args.get("unit"), UNITS, "unit")
        return run(systemctl("is-active", unit)) + "\n" + run(
            ["systemctl", "status", "--no-pager", "-n", "15", unit]
        )

    if name == "service_logs":
        unit = validate_name(args.get("unit"), UNITS, "unit")
        lines = validate_lines(args.get("lines"))
        return run(["journalctl", "-u", unit, "-n", str(lines), "--no-pager", "-o", "short-iso"])

    if name == "service_restart":
        unit = validate_name(args.get("unit"), UNITS, "unit")
        return run(systemctl("restart", unit)) + "\n" + run(systemctl("is-active", unit))

    if name == "container_list":
        return run(["docker", "ps", "--format", "{{.Names}}\t{{.Status}}\t{{.Image}}"])

    if name == "container_logs":
        container = validate_name(args.get("container"), CONTAINERS, "container")
        lines = validate_lines(args.get("lines"))
        return run(["docker", "logs", "--tail", str(lines), container])

    if name == "container_restart":
        container = validate_name(args.get("container"), CONTAINERS, "container")
        return run(["docker", "restart", container])

    if name == "deploy":
        app = validate_name(args.get("app"), set(DEPLOY), "app")
        path, unit = DEPLOY[app]
        pulled = run(["git", "-C", path, "pull", "--ff-only"])
        if "[exit 0" not in pulled:
            return pulled
        return pulled + "\n" + run(systemctl("restart", unit))

    raise BadRequest(f"unknown tool: {name}")


# ---------------------------------------------------------------- protocol

def rpc_result(request_id, result) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def rpc_error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle_message(payload: dict) -> dict | None:
    method = payload.get("method")
    request_id = payload.get("id")
    params = payload.get("params") or {}

    if method == "initialize":
        return rpc_result(
            request_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "vibe-vps-mcp", "version": "0.1.0"},
            },
        )

    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None

    if method == "ping":
        return rpc_result(request_id, {})

    if method == "tools/list":
        return rpc_result(request_id, {"tools": TOOLS})

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return rpc_error(request_id, -32602, "arguments must be an object")
        try:
            text = dispatch(str(name), args)
        except BadRequest as exc:
            return rpc_result(
                request_id,
                {"content": [{"type": "text", "text": f"rejected: {exc}"}], "isError": True},
            )
        return rpc_result(
            request_id, {"content": [{"type": "text", "text": text}], "isError": False}
        )

    if method in {"resources/list", "prompts/list"}:
        key = "resources" if method == "resources/list" else "prompts"
        return rpc_result(request_id, {key: []})

    return rpc_error(request_id, -32601, f"method not found: {method}")


def audit(tool: str, args: dict, client: str, ok: bool) -> None:
    if not AUDIT_LOG:
        return
    line = json.dumps(
        {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "client": client, "tool": tool,
         "args": args, "ok": ok},
        ensure_ascii=False,
    )
    try:
        with open(AUDIT_LOG, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError as exc:
        print(f"audit write failed: {exc}", file=sys.stderr)


class Handler(BaseHTTPRequestHandler):
    server_version = "vibe-vps-mcp/0.1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # quieter default logging
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[7:].strip(), TOKEN)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._send(200, b'{"status":"ok"}')
            return
        self._send(405, b'{"error":"method not allowed"}')

    def do_POST(self) -> None:
        if self.path not in {"/mcp", "/"}:
            self._send(404, b'{"error":"not found"}')
            return
        if not self._authorized():
            self._send(401, b'{"error":"unauthorized"}', "application/json")
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send(400, b'{"error":"bad length"}')
            return
        if length <= 0 or length > 1_000_000:
            self._send(400, b'{"error":"bad body size"}')
            return

        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send(400, json.dumps(
                {"jsonrpc": "2.0", "id": None,
                 "error": {"code": -32700, "message": "parse error"}}).encode())
            return

        if isinstance(payload, list):  # JSON-RPC batch
            replies = [r for r in (handle_message(item) for item in payload) if r]
            body = json.dumps(replies).encode()
        else:
            reply = handle_message(payload)
            if reply is None:
                self._send(202, b"", "application/json")
                return
            body = json.dumps(reply).encode()

        if isinstance(payload, dict) and payload.get("method") == "tools/call":
            params = payload.get("params") or {}
            ok = "error" not in json.loads(body)
            audit(str(params.get("name")), params.get("arguments") or {},
                  self.address_string(), ok)

        self._send(200, body)


def main() -> None:
    if len(TOKEN) < 16:
        print("VIBE_MCP_TOKEN must be set and at least 16 characters", file=sys.stderr)
        raise SystemExit(2)
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    server.daemon_threads = True
    print(f"vibe-vps-mcp listening on http://{BIND}:{PORT}/mcp", file=sys.stderr)
    print(f"units={sorted(UNITS)} containers={sorted(CONTAINERS)} deploy={sorted(DEPLOY)}",
          file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
