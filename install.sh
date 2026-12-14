#!/usr/bin/env bash
# vibe-vps-mcp installer. Run as root on the VPS, from the repo directory:
#
#   sudo bash install.sh --units "myapp.service,nginx.service" \
#                       --containers "web,db" \
#                       --deploy "app=/srv/app:app.service"
#
# Secure by default: any allowlist you do not pass stays empty, and the
# corresponding tools reject every call until you fill it in.

set -euo pipefail

UNITS=""
CONTAINERS=""
DEPLOY=""
USE_SUDO=0
DOMAIN=""
PREFIX="/"
SYSTEMD=1
PYTHON_BIN="${PYTHON_BIN:-python3}"

while [ $# -gt 0 ]; do
  case "$1" in
    --units) UNITS="${2:-}"; shift 2 ;;
    --containers) CONTAINERS="${2:-}"; shift 2 ;;
    --deploy) DEPLOY="${2:-}"; shift 2 ;;
    --sudo) USE_SUDO=1; shift ;;
    --domain) DOMAIN="${2:-}"; shift 2 ;;
    --prefix) PREFIX="${2:-/}"; shift 2 ;;
    --no-systemd) SYSTEMD=0; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "run as root (sudo bash $0 ...)" >&2
  exit 1
fi

PY_VERSION="$("$PYTHON_BIN" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
case "$PY_VERSION" in
  3.10|3.11|3.12|3.13|3.14) ;;
  *) echo "need Python 3.10+, found $PY_VERSION" >&2; exit 1 ;;
esac

OPT_DIR="${PREFIX%/}/opt/vibe-vps-mcp"
ETC_DIR="${PREFIX%/}/etc/vibe-vps-mcp"
STATE_DIR="${PREFIX%/}/var/lib/vibe-vps-mcp"
UNIT_DIR="${PREFIX%/}/etc/systemd/system"
SUDOERS_DIR="${PREFIX%/}/etc/sudoers.d"

install -d -m 0755 "$OPT_DIR" "$ETC_DIR" "$UNIT_DIR"
install -d -m 0750 "$STATE_DIR"

if ! getent group vibemcp >/dev/null 2>&1 && [ "$PREFIX" = "/" ]; then
  groupadd --system vibemcp
fi
if ! id -u vibemcp >/dev/null 2>&1 && [ "$PREFIX" = "/" ]; then
  useradd --system --gid vibemcp --no-create-home \
          --home-dir "$STATE_DIR" --shell /usr/sbin/nologin vibemcp
fi

# ------------------------------------------------------------------ server.py
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ ! -f "$SRC_DIR/server.py" ]; then
  echo "server.py not found next to this installer ($SRC_DIR)" >&2
  exit 1
fi
install -m 0644 "$SRC_DIR/server.py" "$OPT_DIR/server.py"

# ------------------------------------------------------------------ env file
if [ -f "$ETC_DIR/env" ]; then
  echo "keeping existing $ETC_DIR/env"
else
  TOKEN="$("$PYTHON_BIN" -c 'import secrets; print(secrets.token_urlsafe(48))')"
  cat > "$ETC_DIR/env" <<EOF
# vibe-vps-mcp configuration. Secrets live only here (mode 0640).
VIBE_MCP_TOKEN=$TOKEN
VIBE_MCP_BIND=127.0.0.1
VIBE_MCP_PORT=8765
VIBE_UNITS=$UNITS
VIBE_CONTAINERS=$CONTAINERS
VIBE_DEPLOY=$DEPLOY
VIBE_MCP_SUDO=$USE_SUDO
VIBE_MCP_AUDIT=$STATE_DIR/audit.log
VIBE_MCP_TIMEOUT=20
EOF
  chmod 0640 "$ETC_DIR/env"
  chown root:vibemcp "$ETC_DIR/env" 2>/dev/null || true
fi

# ------------------------------------------------------------------ systemd
NO_NEW_PRIVS="yes"
if [ "$USE_SUDO" -eq 1 ]; then NO_NEW_PRIVS="no"; fi
EXTRA_RW=""
if [ -n "$DEPLOY" ]; then
  EXTRA_RW=" $(printf '%s\n' "$DEPLOY" | tr ',' '\n' | sed 's/.*=//; s/:.*//' | paste -sd' ' -)"
fi
SUPP_GROUPS="SupplementaryGroups=systemd-journal"
if [ -n "$CONTAINERS" ]; then SUPP_GROUPS="SupplementaryGroups=systemd-journal docker"; fi

cat > "$UNIT_DIR/vibe-vps-mcp.service" <<EOF
[Unit]
Description=vibe-vps-mcp (allowlisted host operations over MCP)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=vibemcp
Group=vibemcp
$SUPP_GROUPS
EnvironmentFile=$ETC_DIR/env
ExecStart=$PYTHON_BIN $OPT_DIR/server.py
Restart=on-failure
RestartSec=2
NoNewPrivileges=$NO_NEW_PRIVS
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
LockPersonality=yes
MemoryDenyWriteExecute=yes
ReadWritePaths=$STATE_DIR$EXTRA_RW

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 "$UNIT_DIR/vibe-vps-mcp.service"

# ------------------------------------------------------------------ sudoers
if [ "$USE_SUDO" -eq 1 ] && [ -n "$UNITS" ]; then
  UNIT_CMDS="$(printf '%s\n' "$UNITS" | tr ',' '\n' |
    sed 's|^[[:space:]]*||; s|[[:space:]]*$||; s|^|/bin/systemctl restart |' |
    paste -sd', ' -)"
  install -d -m 0755 "$SUDOERS_DIR"
  cat > "$SUDOERS_DIR/vibe-vps-mcp" <<EOF
# Allow the vibe-vps-mcp service to restart only its allowlisted units.
Cmnd_Alias VIBE_UNITS_CMDS = $UNIT_CMDS
vibemcp ALL=(root) NOPASSWD: VIBE_UNITS_CMDS
EOF
  chmod 0440 "$SUDOERS_DIR/vibe-vps-mcp"
  visudo -cf "$SUDOERS_DIR/vibe-vps-mcp" >/dev/null
fi

# ------------------------------------------------------------------ proxy
if [ -n "$DOMAIN" ] && [ -d "${PREFIX%/}/etc/caddy" ]; then
  mkdir -p "${PREFIX%/}/etc/caddy/conf.d"
  cat > "${PREFIX%/}/etc/caddy/conf.d/vibe-vps-mcp.caddy" <<EOF
$DOMAIN {
	encode zstd gzip
	request_body {
		max_size 1MB
	}
	reverse_proxy 127.0.0.1:8765
}
EOF
  systemctl reload caddy 2>/dev/null || true
fi

if [ "$SYSTEMD" -eq 1 ] && [ "$PREFIX" = "/" ]; then
  systemctl daemon-reload
  systemctl enable --now vibe-vps-mcp
  sleep 1
  systemctl --no-pager --lines=5 status vibe-vps-mcp || true
fi

echo
echo "installed. endpoint: http://127.0.0.1:8765/mcp"
echo "config:   $ETC_DIR/env"
echo "token:    $(grep '^VIBE_MCP_TOKEN=' "$ETC_DIR/env" | cut -d= -f2-)"
echo
echo "next: edit the allowlists in $ETC_DIR/env, then: systemctl restart vibe-vps-mcp"
