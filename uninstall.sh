#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="$(command -v python3 || true)"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "[error] python3 is required but was not found in PATH." >&2
  exit 1
fi

PLUGIN_DST="$HOME/.gemini/config/plugins/context-handoff"
HOOKS_DST="$HOME/.agents/hooks"
SKILL_DST="$HOME/.agents/skills/handoff/SKILL.md"
RELAY_SOCK="$HOME/.gemini/antigravity/sidecar_data/context-handoff/handoff_panel/relay.sock"

echo "==> Uninstalling antigravity-context-handoff"

# 1. Stop running handoff_panel sidecar if present
if [[ -S "$RELAY_SOCK" ]] && command -v lsof >/dev/null 2>&1; then
  PID="$(lsof -t "$RELAY_SOCK" 2>/dev/null | head -n 1 || true)"
  if [[ -n "$PID" ]]; then
    kill "$PID" 2>/dev/null || true
    echo "    Stopped handoff_panel sidecar (PID $PID)"
  fi
fi

# 2. Remove hooks registrations cleanly without touching other hooks
"$PYTHON_BIN" - <<'PY'
import json, pathlib

home = pathlib.Path.home()

def load_json(path: pathlib.Path) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None

def save_json(path: pathlib.Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)

# Antigravity hooks.json
agy_path = home / ".gemini" / "config" / "hooks.json"
agy = load_json(agy_path)
if agy and "context-guard" in agy:
    del agy["context-guard"]
    save_json(agy_path, agy)
    print(f"    Removed context-guard from {agy_path}")

# Codex & Claude nested hooks
for cfg_path in (home / ".codex" / "hooks.json", home / ".claude" / "settings.json"):
    cfg = load_json(cfg_path)
    if not cfg or not isinstance(cfg.get("hooks"), dict):
        continue
    changed = False
    for ev_key, items in list(cfg["hooks"].items()):
        if not isinstance(items, list):
            continue
        new_items = [
            it for it in items
            if "context-guard.py" not in json.dumps(it, ensure_ascii=False)
        ]
        if len(new_items) != len(items):
            changed = True
            if new_items:
                cfg["hooks"][ev_key] = new_items
            else:
                del cfg["hooks"][ev_key]
    if changed:
        save_json(cfg_path, cfg)
        print(f"    Removed context-guard entries from {cfg_path}")
PY

# 3. Remove plugin, hooks scripts, and skill
rm -rf "$PLUGIN_DST"
rm -f "$HOOKS_DST/context-guard.py" "$HOOKS_DST/auto-handoff.py" "$HOOKS_DST/update-cache-ttl.py"
rm -f "$SKILL_DST"

# 4. Remove optional LaunchAgent if installed
PLIST_PATH="$HOME/Library/LaunchAgents/com.agents.cache-ttl-sync.plist"
if [[ -f "$PLIST_PATH" ]]; then
  launchctl bootout "gui/$(id -u)" "$PLIST_PATH" >/dev/null 2>&1 || true
  rm -f "$PLIST_PATH"
  echo "    Removed LaunchAgent: $PLIST_PATH"
fi

echo "==> Uninstall complete."
echo "    Preserved your handoff history at $HOME/.agents/handoffs/"
echo "    Preserved your policy file (if any) at $HOOKS_DST/cache_ttl_policy.json"
