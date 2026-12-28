#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="copy"
ANTIGRAVITY_ONLY=0
WITH_TTL_LAUNCHD=0
NO_RELOAD=0
IDLE_SEC_OVERRIDE=""

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --link              Symlink installed files to this git repo (dev/maintainer mode)
  --idle-sec <sec>    Set a fixed global auto-handoff idle timeout in seconds (5-7200)
                      (omit to use per-model-family defaults in cache_ttl_policy.json)
  --antigravity-only  Only register Antigravity hooks (skip Codex / Claude Code)
  --with-ttl-launchd  (macOS) Also install daily LaunchAgent for update-cache-ttl.py
  --no-reload         Skip reloading running sidecar / MCP server
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --link)
      MODE="link"
      shift
      ;;
    --idle-sec)
      if [[ $# -lt 2 ]] || ! [[ "$2" =~ ^[0-9]+$ ]] || (( "$2" < 5 || "$2" > 7200 )); then
        echo "[error] --idle-sec requires an integer between 5 and 7200" >&2
        exit 1
      fi
      IDLE_SEC_OVERRIDE="$2"
      shift 2
      ;;
    --antigravity-only)
      ANTIGRAVITY_ONLY=1
      shift
      ;;
    --with-ttl-launchd)
      WITH_TTL_LAUNCHD=1
      shift
      ;;
    --no-reload)
      NO_RELOAD=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

PYTHON_BIN="$(command -v python3 || true)"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "[error] python3 is required but was not found in PATH." >&2
  exit 1
fi

PLUGIN_DST="$HOME/.gemini/config/plugins/context-handoff"
HOOKS_DST="$HOME/.agents/hooks"
SKILL_DST="$HOME/.agents/skills/handoff"
HANDOFFS_DIR="$HOME/.agents/handoffs"

install_file() {
  local src="$1"
  local dst="$2"
  mkdir -p "$(dirname "$dst")"
  rm -f "$dst"
  if [[ "$MODE" == "link" ]]; then
    ln -s "$src" "$dst"
  else
    cp -p "$src" "$dst"
  fi
}

echo "==> Installing antigravity-context-handoff (mode: $MODE)"

# 1. Install Antigravity plugin (real directories + individual files for full scanner compatibility)
if [[ -L "$PLUGIN_DST" ]]; then
  rm -f "$PLUGIN_DST"
fi
for rel in \
  "plugin.json" \
  "mcp_config.json" \
  "bin/server.py" \
  "sidecars/handoff_panel/main.mjs" \
  "sidecars/handoff_panel/package.json" \
  "sidecars/handoff_panel/sidecar.json" \
  "ui/card.html" \
  "ui/src/app.ts"
do
  install_file "$REPO_DIR/plugin/$rel" "$PLUGIN_DST/$rel"
done
chmod +x "$REPO_DIR/plugin/bin/server.py"
[[ "$MODE" == "copy" ]] && chmod +x "$PLUGIN_DST/bin/server.py"

# 2. Install hooks & initialize default policy only if missing
mkdir -p "$HOOKS_DST/.state" "$HANDOFFS_DIR"
for name in context-guard.py auto-handoff.py update-cache-ttl.py; do
  install_file "$REPO_DIR/hooks/$name" "$HOOKS_DST/$name"
  chmod +x "$REPO_DIR/hooks/$name"
  [[ "$MODE" == "copy" ]] && chmod +x "$HOOKS_DST/$name"
done

if [[ ! -f "$HOOKS_DST/cache_ttl_policy.json" ]]; then
  cp "$REPO_DIR/hooks/cache_ttl_policy.default.json" "$HOOKS_DST/cache_ttl_policy.json"
  echo "    Initialized $HOOKS_DST/cache_ttl_policy.json from default template"
else
  echo "    Preserved existing $HOOKS_DST/cache_ttl_policy.json"
fi

# Ensure auto_handoff config block exists (and apply --idle-sec override if given)
"$PYTHON_BIN" - "$HOOKS_DST/cache_ttl_policy.json" "$IDLE_SEC_OVERRIDE" <<'PY'
import json, pathlib, sys

policy_path = pathlib.Path(sys.argv[1])
idle_override = sys.argv[2].strip()
data = json.loads(policy_path.read_text(encoding="utf-8"))
changed = False
if not isinstance(data.get("auto_handoff"), dict):
    data["auto_handoff"] = {"enabled": True, "idle_sec": None}
    changed = True
else:
    if "enabled" not in data["auto_handoff"]:
        data["auto_handoff"]["enabled"] = True
        changed = True
    if "idle_sec" not in data["auto_handoff"]:
        data["auto_handoff"]["idle_sec"] = None
        changed = True
if idle_override:
    data["auto_handoff"]["idle_sec"] = int(idle_override)
    changed = True
    print(f"    Configured global auto_handoff.idle_sec = {idle_override}s in {policy_path}")
if changed:
    tmp = policy_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(policy_path)
PY

# 3. Install cross-agent handoff skill
install_file "$REPO_DIR/skills/handoff/SKILL.md" "$SKILL_DST/SKILL.md"

# 4. Safely merge hooks configuration without clobbering existing user hooks
"$PYTHON_BIN" - "$ANTIGRAVITY_ONLY" <<'PY'
import json, pathlib, sys

antigravity_only = sys.argv[1] == "1"
home = pathlib.Path.home()
guard_script = str(home / ".agents" / "hooks" / "context-guard.py")

def load_json(path: pathlib.Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        raise SystemExit(f"[error] Failed to parse {path}: {exc}")

def save_json(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)

# Antigravity ~/.gemini/config/hooks.json
agy_hooks_path = home / ".gemini" / "config" / "hooks.json"
agy_hooks = load_json(agy_hooks_path)
agy_hooks["context-guard"] = {
    "enabled": True,
    "PreInvocation": [
        {
            "type": "command",
            "command": f"python3 -B {guard_script} --agent antigravity --event pre_invocation",
            "timeout": 5,
        }
    ],
    "PostInvocation": [
        {
            "type": "command",
            "command": f"python3 -B {guard_script} --agent antigravity --event post_invocation",
            "timeout": 5,
        }
    ],
    "Stop": [
        {
            "type": "command",
            "command": f"python3 -B {guard_script} --agent antigravity --event stop",
            "timeout": 5,
        }
    ],
}
save_json(agy_hooks_path, agy_hooks)
print(f"    Updated Antigravity hooks in {agy_hooks_path}")

def upsert_nested_hooks(cfg_path: pathlib.Path, agent: str, events: list[tuple[str, str]]) -> None:
    cfg = load_json(cfg_path)
    hooks_obj = cfg.get("hooks")
    if not isinstance(hooks_obj, dict):
        hooks_obj = {}
        cfg["hooks"] = hooks_obj
    for ev_key, ev_arg in events:
        items = hooks_obj.get(ev_key)
        if not isinstance(items, list):
            items = []
        filtered = [
            it for it in items
            if "context-guard.py" not in json.dumps(it, ensure_ascii=False)
        ]
        filtered.append({
            "hooks": [
                {
                    "type": "command",
                    "command": f"python3 -B {guard_script} --agent {agent} --event {ev_arg}",
                    "timeout": 5,
                }
            ]
        })
        hooks_obj[ev_key] = filtered
    save_json(cfg_path, cfg)
    print(f"    Updated {agent} hooks in {cfg_path}")

if not antigravity_only:
    if (home / ".codex").is_dir():
        upsert_nested_hooks(
            home / ".codex" / "hooks.json",
            "codex",
            [
                ("UserPromptSubmit", "user_prompt"),
                ("Stop", "stop"),
                ("Interrupt", "interrupt"),
                ("PreCompact", "pre_compact"),
                ("PostCompact", "post_compact"),
            ],
        )
    if (home / ".claude").is_dir():
        upsert_nested_hooks(
            home / ".claude" / "settings.json",
            "claude",
            [
                ("UserPromptSubmit", "user_prompt"),
                ("PreCompact", "pre_compact"),
                ("PostCompact", "post_compact"),
            ],
        )
PY

# 5. Optional macOS LaunchAgent for daily cache TTL calibration
if [[ "$WITH_TTL_LAUNCHD" -eq 1 ]]; then
  if [[ "$(uname -s)" == "Darwin" ]]; then
    PLIST_PATH="$HOME/Library/LaunchAgents/com.agents.cache-ttl-sync.plist"
    mkdir -p "$HOME/Library/LaunchAgents"
    cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.agents.cache-ttl-sync</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>-B</string>
    <string>$HOOKS_DST/update-cache-ttl.py</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>4</integer>
    <key>Minute</key>
    <integer>30</integer>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>StandardOutPath</key>
  <string>$HOOKS_DST/.state/cache-ttl-sync.log</string>
  <key>StandardErrorPath</key>
  <string>$HOOKS_DST/.state/cache-ttl-sync.log</string>
</dict>
</plist>
EOF
    launchctl bootout "gui/$(id -u)" "$PLIST_PATH" >/dev/null 2>&1 || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH" >/dev/null 2>&1 || true
    echo "    Installed macOS LaunchAgent: $PLIST_PATH"
  else
    echo "    [skip] --with-ttl-launchd is only supported on macOS"
  fi
fi

# 6. Reload running sidecar / MCP server when available
if [[ "$NO_RELOAD" -eq 0 ]]; then
  RELAY_SOCK="$HOME/.gemini/antigravity/sidecar_data/context-handoff/handoff_panel/relay.sock"
  if [[ -S "$RELAY_SOCK" ]] && command -v lsof >/dev/null 2>&1; then
    OLD_PID="$(lsof -t "$RELAY_SOCK" 2>/dev/null | head -n 1 || true)"
    if [[ -n "$OLD_PID" ]]; then
      kill "$OLD_PID" 2>/dev/null || true
      NEW_PID=""
      for _ in $(seq 1 12); do
        sleep 1
        CAND="$(lsof -t "$RELAY_SOCK" 2>/dev/null | head -n 1 || true)"
        if [[ -n "$CAND" && "$CAND" != "$OLD_PID" ]]; then
          NEW_PID="$CAND"
          break
        fi
      done
      if [[ -n "$NEW_PID" ]]; then
        echo "    Restarted handoff_panel sidecar (PID $OLD_PID -> $NEW_PID)"
      else
        echo "    Stopped old handoff_panel sidecar (PID $OLD_PID); restart Antigravity if it does not respawn automatically"
      fi
    fi
  fi

  if [[ -n "${ANTIGRAVITY_LS_ADDRESS:-}" && -n "${ANTIGRAVITY_CSRF_TOKEN:-}" ]] && command -v curl >/dev/null 2>&1; then
    if curl -sf -H "Content-Type: application/json" \
      -H "x-codeium-csrf-token: ${ANTIGRAVITY_CSRF_TOKEN}" \
      -d '{"serverName": "context-handoff_handoff"}' \
      "http://${ANTIGRAVITY_LS_ADDRESS}/exa.language_server_pb.LanguageServerService/RefreshMcpServers" >/dev/null; then
      echo "    Refreshed MCP server: context-handoff_handoff"
    fi
  else
    echo "    Tip: Restart Antigravity (or click 'Refresh MCP Servers' in settings) to activate the plugin."
  fi
fi

echo "==> Done! Handoff files will be saved under $HANDOFFS_DIR"
