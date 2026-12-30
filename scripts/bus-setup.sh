#!/usr/bin/env bash
# Idempotent setup for the shared Gatekeeper-backed Jim agent bus across:
#   - Local Mac: Claude Code channel plugin, Codex CLI MCP, Antigravity (agy) MCP + hooks, shared skill
#   - Remote computer.jimmyhmiller.com (with --remote): server + CLI + Claude channel plugin + Codex MCP + skill
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
REMOTE_HOST="${JIM_BUS_REMOTE_HOST:-computer.jimmyhmiller.com}"
DO_REMOTE=0
for arg in "$@"; do
    case "$arg" in
        --remote) DO_REMOTE=1 ;;
        -h|--help)
            echo "usage: $0 [--remote]"
            exit 0
            ;;
        *)
            echo "unknown arg: $arg" >&2
            exit 2
            ;;
    esac
done

echo "==> 1. Symlink ~/.local/bin/jim-bus"
mkdir -p "$HOME/.local/bin"
ln -sf "$REPO/shell-integration/bus/bus.py" "$HOME/.local/bin/jim-bus"
chmod +x "$REPO/shell-integration/bus/bus.py" "$REPO/shell-integration/bus/server.py" "$REPO/shell-integration/bus/watch-bus"

echo "==> 2. Install jim-bus skill (agents, claude, gemini)"
for dir in "$HOME/.agents/skills" "$HOME/.claude/skills" "$HOME/.gemini/skills"; do
    mkdir -p "$dir"
    rm -rf "$dir/jim-bus"
    ln -s "$REPO/skills/jim-bus" "$dir/jim-bus"
done

echo "==> 3. Register local Claude Code channel plugin (jim@jim-local) + shell wrapper"
if command -v claude >/dev/null 2>&1; then
    claude plugin uninstall jim@jim-local >/dev/null 2>&1 || true
    claude plugin marketplace remove jim-local >/dev/null 2>&1 || true
    claude plugin marketplace add "$REPO/channel-plugin"
    claude plugin install jim@jim-local
fi
WRAPPER_LINE="[ -r \"$REPO/shell-integration/bus/claude-wrapper.sh\" ] && . \"$REPO/shell-integration/bus/claude-wrapper.sh\""
for rc in "$HOME/.zshrc"; do
    touch "$rc"
    if ! grep -Fq "claude-wrapper.sh" "$rc"; then
        printf '\n# jim-bus: auto-attach Claude channel on interactive runs\n%s\n' "$WRAPPER_LINE" >> "$rc"
    fi
done

echo "==> 4. Register Codex CLI MCP server (jim-bus)"
if command -v codex >/dev/null 2>&1; then
    codex mcp remove jim-bus >/dev/null 2>&1 || true
    codex mcp add jim-bus -- "$HOME/.local/bin/jim-bus" mcp --runtime codex
fi

echo "==> 5. Configure Antigravity (agy) MCP server + inbox hooks"
mkdir -p "$HOME/.gemini/config"
python3 - "$HOME/.gemini/config/mcp_config.json" "$HOME/.local/bin/jim-bus" <<'PY'
import json, sys
from pathlib import Path

path = Path(sys.argv[1])
bin_path = sys.argv[2]
data = {}
if path.is_file():
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = {}
servers = data.setdefault("mcpServers", {})
servers["jim-bus"] = {
    "command": bin_path,
    "args": ["mcp", "--runtime", "agy", "--announce", "--wake-pane"],
}
path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY

python3 - "$HOME/.gemini/config/hooks.json" "$HOME/.local/bin/jim-bus" <<'PY'
import json, sys
from pathlib import Path

path = Path(sys.argv[1])
bin_path = sys.argv[2]
data = {}
if path.is_file():
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = {}
data["jim-bus-inbox"] = {
    "enabled": True,
    "SessionStart": [
        {"type": "command", "command": f"{bin_path} agy-hook", "timeout": 5}
    ],
    "PreInvocation": [
        {"type": "command", "command": f"{bin_path} agy-hook", "timeout": 5}
    ],
}
path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY

echo "==> 5b. Clean up legacy macOS LaunchAgent (Jim Coil now owns local Codex bridge)"
PLIST="$HOME/Library/LaunchAgents/com.jimmyhmiller.jim-bus-codex.plist"
if [ -f "$PLIST" ]; then
    launchctl bootout "gui/$(id -u)/com.jimmyhmiller.jim-bus-codex" >/dev/null 2>&1 || true
    rm -f "$PLIST"
fi

if [ "$DO_REMOTE" = "1" ]; then
    echo "==> 6. Configure $REMOTE_HOST (Claude plugin, managed-settings, Codex MCP, skill)"
    ssh -o BatchMode=yes "$REMOTE_HOST" 'mkdir -p ~/.local/share/jim-bus/channel-plugin/.claude-plugin ~/.local/share/jim-bus/channel-plugin/jim/.claude-plugin ~/.local/bin ~/.claude/skills/jim-bus ~/.agents/skills/jim-bus'
    scp -q "$REPO/shell-integration/bus/server.py" "$REPO/shell-integration/bus/bus.py" "$REPO/shell-integration/bus/claude-wrapper.sh" "$REMOTE_HOST:~/.local/share/jim-bus/"
    scp -q "$REPO/skills/jim-bus/SKILL.md" "$REMOTE_HOST:~/.claude/skills/jim-bus/SKILL.md"
    scp -q "$REPO/skills/jim-bus/SKILL.md" "$REMOTE_HOST:~/.agents/skills/jim-bus/SKILL.md"
    scp -q "$REPO/channel-plugin/.claude-plugin/marketplace.json" "$REMOTE_HOST:~/.local/share/jim-bus/channel-plugin/.claude-plugin/"
    scp -q "$REPO/channel-plugin/jim/.claude-plugin/plugin.json" "$REPO/channel-plugin/jim/.mcp.json" "$REMOTE_HOST:~/.local/share/jim-bus/channel-plugin/jim/"
    scp -q "$REPO/channel-plugin/managed-settings.json" "$REMOTE_HOST:~/.local/share/jim-bus/channel-plugin/"
    ssh -o BatchMode=yes "$REMOTE_HOST" 'bash -l' <<'REMOTE_EOF'
set -euo pipefail
mv ~/.local/share/jim-bus/channel-plugin/jim/plugin.json ~/.local/share/jim-bus/channel-plugin/jim/.claude-plugin/plugin.json
chmod +x ~/.local/share/jim-bus/server.py ~/.local/share/jim-bus/bus.py
ln -sf ~/.local/share/jim-bus/bus.py ~/.local/bin/jim-bus
sudo systemctl restart jim-bus.service

# Install Claude Code managed-settings for --channels plugin:jim@jim-local
sudo mkdir -p /etc/claude-code
if [ ! -f /etc/claude-code/managed-settings.json ]; then
    sudo cp ~/.local/share/jim-bus/channel-plugin/managed-settings.json /etc/claude-code/managed-settings.json
fi

if command -v claude >/dev/null 2>&1; then
    claude plugin uninstall jim@jim-local >/dev/null 2>&1 || true
    claude plugin marketplace remove jim-local >/dev/null 2>&1 || true
    claude plugin marketplace add ~/.local/share/jim-bus/channel-plugin
    claude plugin install jim@jim-local
fi
for rc in ~/.zshrc ~/.bashrc; do
    touch "$rc"
    if ! grep -Fq "claude-wrapper.sh" "$rc"; then
        printf '\n# jim-bus: auto-attach Claude channel on interactive runs\n[ -r "$HOME/.local/share/jim-bus/claude-wrapper.sh" ] && . "$HOME/.local/share/jim-bus/claude-wrapper.sh"\n' >> "$rc"
    fi
done

if command -v codex >/dev/null 2>&1; then
    codex mcp remove jim-bus >/dev/null 2>&1 || true
    codex mcp add jim-bus -- /home/jimmyhmiller/.local/bin/jim-bus mcp --runtime codex
    sudo tee /etc/systemd/system/jim-bus-codex.service >/dev/null <<SVC
[Unit]
Description=jim-bus codex — live Codex TUI auto-wakeup bridge
After=network-online.target jim-bus.service

[Service]
Type=simple
User=jimmyhmiller
Group=jimmyhmiller
Environment=PATH=/home/jimmyhmiller/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 -u /home/jimmyhmiller/.local/share/jim-bus/bus.py codex
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
SVC
    sudo systemctl daemon-reload
    sudo systemctl enable --now jim-bus-codex.service
    sudo systemctl restart jim-bus-codex.service
fi
~/.local/bin/jim-bus status
REMOTE_EOF
fi

echo "==> Done. Local bus status:"
"$HOME/.local/bin/jim-bus" status
