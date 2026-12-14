# vibe-vps-mcp

A deliberately small MCP server that gives an agent a **fixed, allowlisted set of
operations on one host** over HTTP: read logs, check status, restart a named
service, restart a named container, or run `git pull` in a directory you chose.

It is not a shell. It is not SSH. There is no `run_command` tool, and there
never will be: every operation is a fixed argv template, and every variable
argument is validated against a regex *and* a per-deployment allowlist.

```
agent ──HTTPS+Bearer──► reverse proxy ──► 127.0.0.1:8765 (this server)
                                              │
                                              ├─ systemctl / journalctl
                                              ├─ docker
                                              └─ git
```

Pure Python 3.10+ standard library. No dependencies, no build step, no `pip`.

## Why not just SSH

SSH hands out a shell. Once an agent has it, the blast radius is "whatever that
user can do", which on most VPSes is everything. This server inverts that: you
declare the verbs up front, and an agent can only pick from them and can only
name resources you listed. If it goes wrong, the worst case is bounded by your
allowlist, and every call is in an audit log.

## Quick start

On the VPS, as root, from this directory:

```bash
sudo bash install.sh \
  --units "myapp.service,nginx.service" \
  --containers "web,db" \
  --deploy "app=/srv/app:myapp.service" \
  --sudo
```

That creates:

| Path | Contents |
| --- | --- |
| `/opt/vibe-vps-mcp/server.py` | the server |
| `/etc/vibe-vps-mcp/env` | token + allowlists (mode 0640, owned by `root:vibemcp`) |
| `/etc/systemd/system/vibe-vps-mcp.service` | unit, hardened, binds loopback only |
| `/etc/sudoers.d/vibe-vps-mcp` | only when `--sudo`; restart rights for listed units only |

It prints the bearer token at the end, then:

```bash
curl -s localhost:8765/healthz          # {"status":"ok"}
journalctl -u vibe-vps-mcp -n 20        # startup line shows the active allowlists
```

Then edit `/etc/vibe-vps-mcp/env` and `systemctl restart vibe-vps-mcp` whenever
the allowlists change. The installer never overwrites an existing env file.

## Configuration

Everything lives in `/etc/vibe-vps-mcp/env`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `VIBE_MCP_TOKEN` | generated | bearer token, minimum 16 chars; rotate by editing and restarting |
| `VIBE_MCP_BIND` | `127.0.0.1` | keep it on loopback and put TLS in front |
| `VIBE_MCP_PORT` | `8765` | listen port |
| `VIBE_UNITS` | empty | comma-separated systemd units the service tools may touch |
| `VIBE_CONTAINERS` | empty | comma-separated container names |
| `VIBE_DEPLOY` | empty | `name=/path/to/repo:unit.service` pairs for `deploy` |
| `VIBE_MCP_SUDO` | `0` | `1` prefixes privileged verbs with `sudo -n` (needs the sudoers drop-in) |
| `VIBE_MCP_AUDIT` | empty | JSONL audit log path |
| `VIBE_MCP_TIMEOUT` | `20` | per-command timeout, seconds |
| `VIBE_MCP_MAX_OUTPUT` | `8000` | output truncation limit, characters |

Empty allowlist means the tool rejects every call. That is intentional: an
installed-but-unconfigured server is inert.

## Tools

| Tool | Arguments | Effect |
| --- | --- | --- |
| `host_status` | none | `uptime`, `free -h`, `df -h /` |
| `service_status` | `unit` | `systemctl is-active` + recent status lines |
| `service_logs` | `unit`, `lines` (1-500) | `journalctl -u <unit> -n <lines>` |
| `service_restart` | `unit` | `systemctl restart <unit>` |
| `container_list` | none | `docker ps` |
| `container_logs` | `container`, `lines` (1-500) | `docker logs --tail <lines>` |
| `container_restart` | `container` | `docker restart <container>` |
| `deploy` | `app` | `git -C <path> pull --ff-only`, then restart its unit |

`unit` and `container` must match `^[A-Za-z0-9_.@-]{1,64}$` and appear in the
allowlist. No argument is ever interpolated into a shell string, because no
shell is used.

## Exposing it

Never publish port 8765 directly. Terminate TLS and reverse proxy:

```caddyfile
mcp.example.com {
	encode zstd gzip
	request_body {
		max_size 1MB
	}
	reverse_proxy 127.0.0.1:8765
}
```

`install.sh --domain mcp.example.com` writes this into `/etc/caddy/conf.d/`
when Caddy is installed.

If your client publishes stable egress ranges, add an IP allowlist on top of the
token. Treat the token as a secret: rotate it if it ever touches a log, a
screenshot or a chat message.

## Registering as an MCP connector

In Mistral Studio, add a **custom connector** pointing at
`https://mcp.example.com/mcp` with header `Authorization: Bearer <token>`, then
enable it for the workspace. Any MCP client that speaks Streamable HTTP works
the same way.

## Testing

```bash
python3 tests/smoke_test.py
```

Twelve checks, no network and no root needed: auth enforcement, JSON-RPC shape,
allowlist rejection, shell-metacharacter rejection, output clamping, audit log.

Manual check of a live server:

```bash
TOKEN=$(grep '^VIBE_MCP_TOKEN=' /etc/vibe-vps-mcp/env | cut -d= -f2-)
curl -s -X POST localhost:8765/mcp \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## Known limits

- **`--sudo` disables `NoNewPrivileges`.** Delegated restarts need setuid sudo to
  work. Without `--sudo`, no unit can be restarted by this process at all.
- **Docker group membership is root-equivalent.** Skip `--containers` if you do
  not need container tools.
- **`deploy` executes whatever `git pull` and the restart trigger do.** Git hooks,
  migrations and post-restart code all execute. If that is unacceptable, do not
  configure `VIBE_DEPLOY`.
- **No session state.** Every request is authenticated independently; there is no
  streaming/SSE channel, only request-response JSON-RPC, which is what the simple
  tools here need.
- **Single host.** One process, one machine. Fan out by running one instance per
  host.

## License

Not included yet. Add one before accepting outside contributions.
