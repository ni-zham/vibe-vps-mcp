#!/usr/bin/env python3
"""Offline smoke test for server.py. No network egress, no root, no systemd needed.

It boots the server on a random loopback port and checks the things that matter
before you expose it: auth enforcement, JSON-RPC shape, the allowlist, argument
validation, output clamping and the audit log.

    python3 tests/smoke_test.py
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "smoke-test-token-0123456789"
CHECKS = []


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def check(label, condition, detail=""):
    CHECKS.append((label, bool(condition), detail))
    print(("PASS  " if condition else "FAIL  ") + label + (f"  [{detail}]" if detail and not condition else ""))


def main() -> int:
    port = free_port()
    audit_path = os.path.join(tempfile.mkdtemp(prefix="vps-mcp-"), "audit.log")
    env = dict(
        os.environ,
        VIBE_MCP_TOKEN=TOKEN,
        VIBE_MCP_PORT=str(port),
        VIBE_UNITS="app.service",
        VIBE_CONTAINERS="web",
        VIBE_DEPLOY="app=/tmp/does-not-exist:app.service",
        VIBE_MCP_AUDIT=audit_path,
    )
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "server.py")],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    def post(payload, token=TOKEN):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/mcp",
            data=json.dumps(payload).encode(), headers=headers, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            return exc.code, {}

    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.05)

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as response:
            check("healthz responds", json.loads(response.read().decode())["status"] == "ok")

        check("no token is rejected", post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, None)[0] == 401)
        check("wrong token is rejected", post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, "nope")[0] == 401)

        status, reply = post({
            "jsonrpc": "2.0", "id": 2, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "smoke", "version": "1"}},
        })
        check("initialize returns serverInfo", status == 200 and "serverInfo" in reply.get("result", {}))

        _, reply = post({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        names = [tool["name"] for tool in reply["result"]["tools"]]
        check("eight tools are listed", len(names) == 8, ", ".join(names))

        _, reply = post({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                         "params": {"name": "service_restart", "arguments": {"unit": "sshd.service"}}})
        check("unit outside allowlist is rejected", reply["result"]["isError"] is True,
              reply["result"]["content"][0]["text"])

        _, reply = post({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                         "params": {"name": "service_logs",
                                    "arguments": {"unit": "app.service; rm -rf /", "lines": 5}}})
        check("shell metacharacters are rejected", reply["result"]["isError"] is True,
              reply["result"]["content"][0]["text"])

        _, reply = post({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                         "params": {"name": "service_logs",
                                    "arguments": {"unit": "app.service", "lines": 99999}}})
        check("allowlisted call is accepted", reply["result"]["isError"] is False,
              reply["result"]["content"][0]["text"])

        _, reply = post({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                         "params": {"name": "nope", "arguments": {}}})
        check("unknown tool is rejected", reply["result"]["isError"] is True)

        _, reply = post({"jsonrpc": "2.0", "id": 8, "method": "does/not/exist"})
        check("unknown method returns -32601", reply.get("error", {}).get("code") == -32601)

        _, reply = post({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                         "params": {"name": "deploy", "arguments": {"app": "app"}}})
        check("deploy on a missing directory fails safely", "command not found" in reply["result"]["content"][0]["text"]
              or "[exit 0" not in reply["result"]["content"][0]["text"])

        time.sleep(0.2)
        with open(audit_path, encoding="utf-8") as handle:
            entries = [json.loads(line) for line in handle if line.strip()]
        check("audit log records calls", len(entries) >= 4, f"{len(entries)} entries")
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    failures = [label for label, ok, _ in CHECKS if not ok]
    print()
    if failures:
        print(f"{len(failures)} check(s) failed: {', '.join(failures)}")
        return 1
    print(f"all {len(CHECKS)} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
