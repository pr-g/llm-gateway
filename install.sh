#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LABEL="com.llm.gateway"
TARGET="$HOME/.local/share/llm-gateway"
CONFIG_DIR="$HOME/.config/llm-gateway"
CONFIG="$CONFIG_DIR/config.json"
STATE="$HOME/.local/state/llm-gateway"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
SYSTEMD_DIR="$HOME/.config/systemd/user"
SYSTEMD_UNIT="$SYSTEMD_DIR/$LABEL.service"
UID_NUM="$(id -u)"

detect_platform() {
    local os arch translated arm64_capable
    os="$(uname -s | tr '[:upper:]' '[:lower:]')"
    arch="$(uname -m)"
    case "$os" in
        linux|darwin) ;;
        *)
            echo "llm-gateway: 暂不支持的系统: ${os}（仅 Linux / macOS）" >&2
            exit 1
            ;;
    esac
    if [ "$os" = darwin ] && [ "$arch" = x86_64 ]; then
        translated="$(sysctl -in sysctl.proc_translated 2>/dev/null || true)"
        arm64_capable="$(sysctl -in hw.optional.arm64 2>/dev/null || true)"
        if [ "$translated" = "1" ] || [ "$arm64_capable" = "1" ]; then
            arch="arm64"
        fi
    fi
    case "$arch" in
        x86_64)          arch="amd64" ;;
        aarch64 | arm64) arch="arm64" ;;
        *)
            echo "llm-gateway: 暂不支持的架构: $arch" >&2
            exit 1
            ;;
    esac
    echo "${os}-${arch}"
}

PLATFORM="$(detect_platform)"
if [ "${1:-}" = "--print-platform" ]; then
    echo "$PLATFORM"
    exit 0
fi

command -v python3 >/dev/null || {
    echo "llm-gateway: 找不到 python3" >&2
    exit 1
}
command -v curl >/dev/null || {
    echo "llm-gateway: 找不到 curl" >&2
    exit 1
}

mkdir -p "$TARGET" "$CONFIG_DIR" "$STATE" "$HOME/.local/bin"
chmod 700 "$CONFIG_DIR" "$STATE"
printf '%s\n' "$ROOT" > "$STATE/source-root"
chmod 600 "$STATE/source-root"

rm -f "$TARGET/providers.py" "$TARGET/pricing.py" "$TARGET/stats.py" \
      "$TARGET/dashboard.html" "$TARGET/admin.html"
rm -rf "$TARGET/__pycache__" "$TARGET/llm_gateway" "$TARGET/web" "$TARGET/vendor"
cp "$ROOT/gateway.py" "$ROOT/llm-gateway-service" "$TARGET/"
cp -R "$ROOT/llm_gateway" "$ROOT/web" "$ROOT/vendor" "$TARGET/"
find "$TARGET/llm_gateway" -type d -name __pycache__ -prune -exec rm -rf {} \;
chmod +x "$TARGET/llm-gateway-service" "$TARGET/gateway.py"

if [ ! -f "$CONFIG" ]; then
    cp "$ROOT/config.example.json" "$CONFIG"
fi
chmod 600 "$CONFIG"

ln -sf "$TARGET/llm-gateway-service" "$HOME/.local/bin/llm-gateway-service"

if [[ "$PLATFORM" == darwin-* ]]; then
    mkdir -p "$HOME/Library/LaunchAgents"
    python3 - "$ROOT/launchd.plist.in" "$PLIST" "$TARGET" "$STATE" "$HOME" <<'PY'
import sys
from pathlib import Path

template, target, target_dir, state, home = sys.argv[1:]
path = ":".join(
    [
        f"{home}/.local/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
)
text = Path(template).read_text(encoding="utf-8")
text = (
    text.replace("__TARGET__", target_dir)
    .replace("__STATE__", state)
    .replace("__HOME__", home)
    .replace("__PATH__", path)
)
target_path = Path(target)
target_path.parent.mkdir(parents=True, exist_ok=True)
temporary = target_path.with_name(target_path.name + ".tmp")
temporary.write_text(text, encoding="utf-8")
temporary.chmod(0o600)
temporary.replace(target_path)
PY

    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
    for _ in {1..50}; do
        launchctl print "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || break
        sleep 0.1
    done

    if ! launchctl bootstrap "gui/$UID_NUM" "$PLIST" 2>/dev/null; then
        sleep 1
        launchctl bootstrap "gui/$UID_NUM" "$PLIST"
    fi
    launchctl kickstart -k "gui/$UID_NUM/$LABEL" 2>/dev/null || true
else
    command -v systemctl >/dev/null || {
        echo "llm-gateway: Linux 需要 systemd user service（找不到 systemctl）" >&2
        exit 1
    }
    mkdir -p "$SYSTEMD_DIR"
    cat > "$SYSTEMD_UNIT" <<EOF
[Unit]
Description=Unified local LLM gateway
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=$TARGET/llm-gateway-service run
Restart=on-failure
RestartSec=2
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
EOF
    chmod 644 "$SYSTEMD_UNIT"
    systemctl --user daemon-reload
    systemctl --user enable "$LABEL.service"
    systemctl --user restart "$LABEL.service"
fi

PORT="$(python3 - "$CONFIG" <<'PY'
import json
import sys

try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    print(int((data.get("listen") or {}).get("port", 8787)))
except Exception:
    print(8787)
PY
)"

healthy=0
for _ in {1..50}; do
    if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
        healthy=1
        break
    fi
    sleep 0.2
done
if [ "$healthy" -ne 1 ]; then
    echo "llm-gateway: 警告：健康检查未通过，查看日志：$STATE/gateway.log" >&2
fi

echo "llm-gateway 已安装（${PLATFORM}）：http://127.0.0.1:${PORT}"
echo "查看状态：llm-gateway-service status"
echo "打开看板：llm-gateway-service ui"
