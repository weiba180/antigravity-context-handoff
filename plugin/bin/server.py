#!/usr/bin/python3
"""MCP server + inline MCP App for Antigravity Desktop Auto Handoff.

Exposes:
  - publish_handoff_card (model + app): writes ~/.agents/handoffs/auto-antigravity-*.md,
    atomically locks state under ~/.agents/hooks/.state/, and renders an inline MCP App card
    (zero aux_pane / global entrypoints).
  - copy_resume_prompt (app-only): writes text directly to macOS clipboard via pbcopy.
  - start_handoff_chat (app-only): creates a new Antigravity conversation via agentapi or
    ConversationService/CreateConversation.
  - ui://handoff/card.html: self-contained single-file HTML MCP App.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import socket
import stat as stat_mod
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
UI_HTML_PATH = PLUGIN_ROOT / "ui" / "card.html"
UI_RESOURCE_URI = "ui://handoff/card.html"

HOME_DIR = Path.home()
HANDOFF_DIR = HOME_DIR / ".agents" / "handoffs"
HOOKS_DIR = HOME_DIR / ".agents" / "hooks"
STATE_DIR = HOOKS_DIR / ".state"
POLICY_PATH = HOOKS_DIR / "cache_ttl_policy.json"
AGENTAPI_BIN = HOME_DIR / ".gemini" / "antigravity" / "bin" / "agentapi"
SIDECAR_RELAY_SOCK = (
    HOME_DIR
    / ".gemini"
    / "antigravity"
    / "sidecar_data"
    / "context-handoff"
    / "handoff_panel"
    / "relay.sock"
)
PBCOPY_BIN = "/usr/bin/pbcopy"
OPEN_BIN = "/usr/bin/open"
TZ = timezone(timedelta(hours=8))

MAX_STATE_BYTES = 262144
STATE_LOCK_TIMEOUT_SEC = 2.0

META_BLOCK_RE = re.compile(r"^\s*<!--\s*auto-handoff-meta\s*\n.*?\n-->\s*", re.DOTALL)
SECRET_REDACT_RE = re.compile(
    r"(?i)(\b(?:bearer|token|api[_-]?key|csrf[_-]?token|secret|password|authorization)\b\s*[:=]\s*['\"]?)"
    r"([^\s'\",;]{6,})"
    r"|\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{16,}|AKIA[0-9A-Z]{16})\b"
)
SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SAFE_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def redact_secrets(text: str) -> str:
    if not text:
        return ""

    def _repl(m: re.Match[str]) -> str:
        if m.group(1):
            return f"{m.group(1)}<REDACTED>"
        return "<REDACTED>"

    return SECRET_REDACT_RE.sub(_repl, text)


def _display_path(p: Path) -> str:
    s = str(p)
    home_s = str(HOME_DIR)
    if s.startswith(home_s + "/"):
        return "~/" + s[len(home_s) + 1 :]
    return s


def build_resume_prompt(handoff_path: str) -> str:
    dp = _display_path(Path(handoff_path))
    return (
        f"请仅读取 `{dp}` 以装载前序上下文并记住其中的负向约束。"
        "本轮先不要读取其他文件、不要执行命令、不要修改文件，也不要自动开始「下一步」；"
        "读完后只用 2–3 句话简要确认已承接的核心背景，然后等待我告知本次想做什么。"
    )


def _load_json_safe(path: Path) -> dict[str, Any] | None:
    fd: int | None = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(path), flags)
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > MAX_STATE_BYTES:
            return None
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None
        if (st.st_mode & 0o022) != 0:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = os.read(fd, 16384)
            if not buf:
                break
            total += len(buf)
            if total > MAX_STATE_BYTES:
                return None
            chunks.append(buf)
        parsed = json.loads(b"".join(chunks).decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass


def _write_bytes_atomic(path: Path, payload: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError("symlink_not_allowed")
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{secrets.token_hex(4)}")
    fd: int | None = None
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp), flags, mode)
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short_write")
            view = view[written:]
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(tmp, path)
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _acquire_state_lock(session_key: str) -> int | None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if STATE_DIR.is_symlink():
            return None
        lock_path = STATE_DIR / f"{session_key}.handoff.lock"
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        deadline = time.monotonic() + STATE_LOCK_TIMEOUT_SEC
        while True:
            fd = os.open(str(lock_path), flags, 0o600)
            st_fd = os.fstat(fd)
            if not stat_mod.S_ISREG(st_fd.st_mode) or (
                hasattr(os, "getuid") and st_fd.st_uid != os.getuid()
            ):
                os.close(fd)
                return None
            acquired = False
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.01)
            if not acquired:
                os.close(fd)
                return None
            try:
                st_path = os.lstat(str(lock_path))
                if (
                    stat_mod.S_ISREG(st_path.st_mode)
                    and st_path.st_dev == st_fd.st_dev
                    and st_path.st_ino == st_fd.st_ino
                ):
                    return fd
            except OSError:
                pass
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except Exception:
                pass
            os.close(fd)
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.01)
    except Exception:
        return None


def _release_state_lock(fd: int | None) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        os.close(fd)
    except Exception:
        pass


_EFFORT_LABELS: dict[str, str] = {
    "xhigh": "XHigh",
    "high": "High",
    "medium": "Medium",
    "low": "Low",
    "minimal": "Minimal",
}

_FALLBACK_CACHE_TTL_SEC: dict[str, int] = {
    "claude": 300,
    "gemini-neon": 1800,
    "gemini-hydrogen": 1800,
    "openai-gpt": 900,
    "deepseek": 3600,
    "default": 900,
}


def _classify_model_family(model_name: str) -> str:
    ml = (model_name or "").strip().lower()
    if not ml:
        return "default"
    if "claude" in ml or "sonnet" in ml or "opus" in ml or "haiku" in ml:
        return "claude"
    if any(k in ml for k in ("neon", "carbon", "orchestrator", "pro")) and "gpt" not in ml:
        return "gemini-neon"
    if any(k in ml for k in ("hydrogen", "helium", "flash", "gemini")):
        return "gemini-hydrogen"
    if any(k in ml for k in ("gpt", "codex", "o1", "o3", "o4")):
        return "openai-gpt"
    if any(k in ml for k in ("deepseek", "doubao", "glm", "kimi", "qwen")):
        return "deepseek"
    return "default"


def _resolve_cache_ttl_sec(model_name: str) -> int:
    fam = _classify_model_family(model_name)
    ttl = _FALLBACK_CACHE_TTL_SEC.get(fam, 900)
    policy = _load_json_safe(POLICY_PATH)
    if isinstance(policy, dict):
        families = policy.get("families")
        if isinstance(families, dict):
            fcfg = families.get(fam) or families.get("default")
            if isinstance(fcfg, dict):
                raw = fcfg.get("effective_block_idle_sec")
                if isinstance(raw, (int, float)) and not isinstance(raw, bool) and 60 <= int(raw) <= 14400:
                    ttl = int(raw)
        overrides = policy.get("user_overrides")
        if isinstance(overrides, dict):
            for key in (fam, (model_name or "").strip()):
                ov = overrides.get(key) if key else None
                if isinstance(ov, dict):
                    raw = ov.get("effective_block_idle_sec")
                    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and 60 <= int(raw) <= 14400:
                        ttl = int(raw)
    return ttl


def _extract_model_from_transcript(transcript_path: str) -> str:
    if not transcript_path:
        return ""
    try:
        p = Path(transcript_path).expanduser()
        st = p.stat()
        if st.st_size <= 0:
            return ""
        tail_bytes = min(st.st_size, 32768)
        with p.open("rb") as f:
            if st.st_size > tail_bytes:
                f.seek(st.st_size - tail_bytes)
            chunk = f.read(tail_bytes).decode("utf-8", errors="ignore")
        for line in reversed(chunk.splitlines()):
            m = re.search(r'"(?:model|model_name|modelName)"\s*:\s*"([^"]{3,80})"', line)
            if m:
                return m.group(1).strip()
    except Exception:
        pass
    return ""


def _classify_model_display(model_name: str) -> str:
    raw = (model_name or "").strip()
    if not raw:
        return "当前模型"
    # Already human-formatted (e.g. "Gemini Neon (High)")
    if " " in raw or "(" in raw:
        return raw

    parts = [p for p in raw.split("-") if p]
    effort = ""
    if parts and parts[-1].lower() in _EFFORT_LABELS:
        effort = _EFFORT_LABELS[parts.pop().lower()]

    # Strip internal routing tags such as "tiered"
    parts = [p for p in parts if p.lower() != "tiered"]
    if not parts:
        return raw

    formatted_parts: list[str] = []
    for p in parts:
        pl = p.lower()
        if pl == "gpt":
            formatted_parts.append("GPT")
        elif pl == "pro":
            formatted_parts.append("Pro")
        elif re.fullmatch(r"\d+(?:\.\d+)*", p):
            formatted_parts.append(p)
        else:
            formatted_parts.append(p[:1].upper() + p[1:])

    base = " ".join(formatted_parts)
    return f"{base} ({effort})" if effort else base


def _find_matching_state(request_token: str, conversation_id: str) -> tuple[str, Path, dict[str, Any]] | tuple[None, None, None]:
    if not STATE_DIR.is_dir():
        return None, None, None

    if conversation_id and SAFE_CONV_ID_RE.match(conversation_id):
        skey = f"antigravity__{conversation_id}"
        path = STATE_DIR / f"{skey}.json"
        data = _load_json_safe(path)
        if data is not None:
            return skey, path, data

    token = request_token.strip()
    now = time.time()
    inflight_candidates: list[tuple[float, str, Path, dict[str, Any]]] = []

    try:
        for p in STATE_DIR.iterdir():
            name = p.name
            if not (name.startswith("antigravity__") and name.endswith(".json")):
                continue
            data = _load_json_safe(p)
            if not data:
                continue
            skey = name[: -len(".json")]
            inflight = data.get("auto_handoff_in_flight")
            pending = data.get("pending_auto_handoff")
            if token:
                if isinstance(inflight, dict) and str(inflight.get("token") or "") == token:
                    return skey, p, data
                if isinstance(pending, dict) and str(pending.get("token") or "") == token:
                    return skey, p, data
            if isinstance(inflight, dict) and not inflight.get("tool_completed"):
                started = float(inflight.get("started_ts") or 0.0)
                if started > 0 and (now - started) <= 240.0:
                    inflight_candidates.append((started, skey, p, data))
    except OSError:
        pass

    if len(inflight_candidates) == 1:
        _, skey, p, data = inflight_candidates[0]
        return skey, p, data

    return None, None, None


def _short8(conv_id: str, slug: str, now_ts: float) -> str:
    if conv_id:
        cleaned = re.sub(r"[^a-z0-9]", "", conv_id.lower())
        if len(cleaned) >= 8:
            return cleaned[:8]
    if slug:
        s = SAFE_SLUG_RE.sub("", slug.lower())[:8]
        if len(s) >= 4:
            return s.ljust(8, "0")[:8]
    return hashlib.sha256(f"handoff:{now_ts}:{secrets.token_hex(4)}".encode()).hexdigest()[:8]


def _format_tokens_label(tokens: int) -> str:
    if tokens <= 0:
        return "热缓存"
    return f"~{max(1, int(round(tokens / 1000.0)))}k tokens"


def _handle_publish_handoff_card(args: dict[str, Any]) -> dict[str, Any]:
    title = str(args.get("title") or "").strip()
    raw_md = str(args.get("markdown") or "").strip()
    if not raw_md:
        raise ValueError("markdown 不能为空")
    if not title:
        for line in raw_md.splitlines():
            s = line.strip()
            if s.startswith("#"):
                title = re.sub(r"^#+\s*(?:Handoff:\s*)?", "", s).strip()
                break
        if not title:
            title = "会话交接单"
    title = redact_secrets(title)[:100]

    clean_md = META_BLOCK_RE.sub("", raw_md).strip()
    clean_md = redact_secrets(clean_md)
    # Keep concise without truncating valid <=80-line handoffs; guard extreme payload (>64KB).
    if len(clean_md.encode("utf-8")) > 65536:
        clean_md = clean_md[:32000] + "\n\n...（内容过长已截断）"

    request_token = str(args.get("request_token") or "").strip()
    conv_arg = str(args.get("conversation_id") or "").strip()
    slug = str(args.get("slug") or "").strip()
    custom_resume = str(args.get("resume_prompt") or "").strip()

    now = time.time()
    now_dt = datetime.fromtimestamp(now, TZ)
    generated_at = now_dt.isoformat(timespec="seconds")
    ts_slug = now_dt.strftime("%Y%m%d-%H%M")
    display_time = now_dt.strftime("%H:%M")

    session_key, state_path, state = _find_matching_state(request_token, conv_arg)
    conv_id = str((state or {}).get("session_id") or conv_arg or "").strip()
    cwd = str((state or {}).get("cwd") or "").strip()
    tx_path = str((state or {}).get("transcript_path") or "").strip()
    model_raw = _extract_model_from_transcript(tx_path) or str((state or {}).get("last_model") or "").strip()
    tokens = int((state or {}).get("last_tokens") or 0)
    inflight = (state or {}).get("auto_handoff_in_flight")
    pending = (state or {}).get("pending_auto_handoff")
    watermark = str(
        (inflight.get("source_watermark") if isinstance(inflight, dict) else "")
        or (pending.get("watermark") if isinstance(pending, dict) else "")
        or (state or {}).get("last_completed_watermark")
        or ""
    ).strip()
    turn_seq = int((state or {}).get("turn_seq") or (state or {}).get("last_completed_turn_seq") or 0)
    idle_sec = int(
        (inflight.get("idle_sec") if isinstance(inflight, dict) and inflight.get("idle_sec") else 0)
        or (pending.get("idle_sec") if isinstance(pending, dict) and pending.get("idle_sec") else 0)
        or ((state or {}).get("handoff_idle_sec") or 0)
        or 600
    )

    short_id = _short8(conv_id, slug, now)
    filename = f"auto-antigravity-{ts_slug}-{short_id}.md"
    out_path = HANDOFF_DIR / filename
    if out_path.exists():
        filename = f"auto-antigravity-{ts_slug}-{short_id}-{secrets.token_hex(2)}.md"
        out_path = HANDOFF_DIR / filename

    meta_lines = [
        "<!-- auto-handoff-meta",
        f"session_key: {session_key or 'manual'}",
        "agent: antigravity",
        f"session_id: {conv_id}",
        f"cwd: {cwd}",
        f"watermark: {watermark}",
        f"turn_seq: {turn_seq}",
        f"generated_at: {generated_at}",
        "mode: llm-hot-cache",
        "-->",
        "",
    ]
    full_file_text = "\n".join(meta_lines) + clean_md + "\n"
    _write_bytes_atomic(out_path, full_file_text.encode("utf-8"), mode=0o600)

    if session_key and state_path is not None:
        lock_fd = _acquire_state_lock(session_key)
        try:
            if lock_fd is not None:
                latest = _load_json_safe(state_path)
                if latest is not None:
                    latest["auto_handoff"] = {
                        "path": str(out_path),
                        "filename": filename,
                        "title": title,
                        "generated_at": generated_at,
                        "watermark": watermark,
                        "turn_seq": turn_seq,
                        "mode": "llm-hot-cache",
                    }
                    if watermark:
                        latest["card_pushed_watermark"] = watermark
                    latest["card_pushed_ts"] = now
                    latest["handoff_eligible"] = False
                    latest["handoff_due_ts"] = 0
                    prev_pending = latest.pop("pending_auto_handoff", None)
                    prev_recent = latest.pop("recent_auto_handoff", None)
                    cur_inflight = latest.get("auto_handoff_in_flight")
                    if not isinstance(cur_inflight, dict) and request_token:
                        matched_meta = None
                        for cand in (prev_pending, prev_recent):
                            if isinstance(cand, dict) and str(cand.get("token") or "") == request_token:
                                matched_meta = cand
                                break
                        if matched_meta is not None:
                            cur_inflight = {
                                "token": request_token,
                                "source_watermark": str(matched_meta.get("watermark") or watermark),
                                "idle_sec": int(matched_meta.get("idle_sec") or idle_sec),
                                "started_ts": float(matched_meta.get("created_ts") or now),
                            }
                    if isinstance(cur_inflight, dict):
                        cur_inflight["tool_completed"] = True
                        cur_inflight["handoff_path"] = str(out_path)
                        cur_inflight["handoff_title"] = title
                        cur_inflight["completed_ts"] = now
                        latest["auto_handoff_in_flight"] = cur_inflight
                    _write_bytes_atomic(
                        state_path,
                        json.dumps(latest, ensure_ascii=False).encode("utf-8"),
                        mode=0o600,
                    )
        finally:
            _release_state_lock(lock_fd)

    resume_prompt = custom_resume if custom_resume else build_resume_prompt(str(out_path))
    model_display = _classify_model_display(model_raw)
    cache_ttl_sec = _resolve_cache_ttl_sec(model_raw)
    cache_expires_at = int(now + cache_ttl_sec)
    exp_dt = datetime.fromtimestamp(cache_expires_at, TZ)
    cache_expires_label = (
        exp_dt.strftime("%H:%M")
        if exp_dt.date() == now_dt.date()
        else f"次日 {exp_dt.strftime('%H:%M')}"
    )

    structured = {
        "title": title,
        "path": str(out_path),
        "filename": filename,
        "displayPath": _display_path(out_path),
        "generatedAt": generated_at,
        "displayTime": display_time,
        "model": model_raw,
        "modelDisplay": model_display,
        "tokens": tokens,
        "tokensLabel": _format_tokens_label(tokens),
        "idleSec": idle_sec,
        "cacheTtlSec": cache_ttl_sec,
        "cacheExpiresAt": cache_expires_at,
        "cacheExpiresLabel": cache_expires_label,
        "conversationId": conv_id,
        "resumePrompt": resume_prompt,
    }
    return {
        "content": [{"type": "text", "text": f"已生成交接卡：{_display_path(out_path)}"}],
        "structuredContent": structured,
    }


def _handle_copy_resume_prompt(args: dict[str, Any]) -> dict[str, Any]:
    text = str(args.get("text") or "")
    if not text:
        raise ValueError("text 不能为空")
    if len(text.encode("utf-8")) > 131072:
        raise ValueError("剪贴板文本过长")
    env = dict(os.environ)
    env.setdefault("LANG", "en_US.UTF-8")
    env.setdefault("LC_ALL", "en_US.UTF-8")
    proc = subprocess.run(
        [PBCOPY_BIN],
        input=text.encode("utf-8"),
        capture_output=True,
        timeout=3.0,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="ignore").strip()
        raise RuntimeError(err or f"pbcopy exit {proc.returncode}")
    return {
        "content": [{"type": "text", "text": "已复制到剪贴板"}],
        "structuredContent": {"ok": True, "length": len(text)},
    }


def _resolve_project_id(conv_id: str) -> str:
    if not conv_id or not SAFE_CONV_ID_RE.match(conv_id):
        return os.environ.get("ANTIGRAVITY_PROJECT_ID") or "outside-of-project"
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if ls_addr and csrf:
        try:
            req = urllib.request.Request(
                f"http://{ls_addr}/product.v1.ConversationService/GetConversation",
                data=json.dumps({"conversationId": conv_id}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": csrf,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                pid = (data.get("metadata") or {}).get("projectId")
                if isinstance(pid, str) and pid.strip():
                    return pid.strip()
        except Exception:
            pass
    if AGENTAPI_BIN.is_file():
        try:
            proc = subprocess.run(
                [str(AGENTAPI_BIN), "get-conversation-metadata", conv_id],
                capture_output=True,
                text=True,
                timeout=8.0,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout.strip())
                resp = data.get("response") or {}
                meta_ev = resp.get("conversationMetadata") or resp.get("conversation_metadata") or {}
                meta = meta_ev.get("metadata") or {}
                pid = meta.get("projectId") or meta.get("project_id")
                if isinstance(pid, str) and pid.strip():
                    return pid.strip()
        except Exception:
            pass
    return os.environ.get("ANTIGRAVITY_PROJECT_ID") or "outside-of-project"


SAFE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,79}$")


def _map_model_tier(model_raw: str) -> str:
    ml = (model_raw or "").strip().lower()
    if "flash_lite" in ml or "lite" in ml:
        return "flash_lite"
    if "flash" in ml or "helium" in ml or "hydrogen" in ml:
        return "flash"
    return "pro"


def _resolve_target_model(model_raw: str) -> tuple[str, str]:
    raw = (model_raw or "").strip()
    tier = _map_model_tier(raw)
    if raw and SAFE_MODEL_ID_RE.match(raw):
        return raw, tier
    return tier, tier


def _call_sidecar_relay(payload: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    if not SIDECAR_RELAY_SOCK.exists():
        raise RuntimeError("handoff sidecar relay socket 不存在")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(SIDECAR_RELAY_SOCK))
        sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            buf = sock.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
        raw = b"".join(chunks).decode("utf-8", errors="ignore").strip()
        if not raw:
            raise RuntimeError("sidecar relay 返回为空")
        parsed = json.loads(raw.splitlines()[0])
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            raise RuntimeError(str((parsed or {}).get("error") or "sidecar relay 执行失败"))
        return parsed
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _handle_start_handoff_chat(args: dict[str, Any]) -> dict[str, Any]:
    prompt = str(args.get("resume_prompt") or "").strip()
    if not prompt:
        raise ValueError("resume_prompt 不能为空")
    source_conv_id = str(args.get("conversation_id") or "").strip()
    title = str(args.get("title") or "").strip()[:100]
    target_model, fallback_tier = _resolve_target_model(str(args.get("model") or ""))

    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if ls_addr and csrf:
        project_id = _resolve_project_id(source_conv_id)
        models_to_try = [target_model] if target_model == fallback_tier else [target_model, fallback_tier]
        for cand_model in models_to_try:
            payload: dict[str, Any] = {
                "model": cand_model,
                "prompt": [{"text": prompt}],
            }
            if project_id and project_id != "outside-of-project":
                payload["projectId"] = project_id
            if title:
                payload["title"] = title
            req = urllib.request.Request(
                f"http://{ls_addr}/product.v1.ConversationService/CreateConversation",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": csrf,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    conv = data.get("conversation") or {}
                    new_id = str(conv.get("id") or "")
                    if new_id:
                        return {
                            "content": [{"type": "text", "text": f"已新开会话：{new_id}"}],
                            "structuredContent": {"ok": True, "conversationId": new_id, "via": "conversation_service"},
                        }
            except Exception:
                continue

    # Primary headless fallback when MCP server lacks ANTIGRAVITY_* env vars:
    # relay through the env-bearing handoff_panel sidecar over 0600 Unix socket.
    relay_err = ""
    try:
        relayed = _call_sidecar_relay(
            {
                "op": "create_conversation",
                "source_conv_id": source_conv_id,
                "prompt": prompt,
                "title": title,
                "model": target_model,
                "fallback_model": fallback_tier,
            },
            timeout=15.0,
        )
        new_id = str(relayed.get("conversationId") or "")
        return {
            "content": [{"type": "text", "text": f"已新开会话：{new_id or 'ok'}"}],
            "structuredContent": {"ok": True, "conversationId": new_id, "via": "sidecar_relay"},
        }
    except Exception as exc:
        relay_err = str(exc)

    if not AGENTAPI_BIN.is_file():
        raise RuntimeError(relay_err or "未找到 agentapi 且 sidecar relay 不可用")

    project_id = _resolve_project_id(source_conv_id)
    cmd = [str(AGENTAPI_BIN), "new-conversation", f"--model={target_model}"]
    if title:
        cmd.append(f"--title={title}")
    cmd.append(prompt)
    env = dict(os.environ)
    env["ANTIGRAVITY_PROJECT_ID"] = project_id
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20.0, env=env, check=False)
    out = proc.stdout.strip()
    err = proc.stderr.strip()
    if proc.returncode != 0:
        raise RuntimeError(relay_err or out or err or f"agentapi exit {proc.returncode}")
    parsed: dict[str, Any] = {}
    try:
        parsed = json.loads(out) if out else {}
    except Exception:
        pass
    resp = parsed.get("response") or {}
    new_id = str(
        ((resp.get("newConversation") or {}).get("conversationId"))
        or resp.get("conversationId")
        or parsed.get("conversationId")
        or parsed.get("id")
        or ""
    )
    return {
        "content": [{"type": "text", "text": f"已新开会话：{new_id or 'ok'}"}],
        "structuredContent": {"ok": True, "conversationId": new_id, "via": "agentapi"},
    }


def _handle_start_empty_chat(args: dict[str, Any]) -> dict[str, Any]:
    source_conv_id = str(args.get("conversation_id") or "").strip()
    target_model, fallback_tier = _resolve_target_model(str(args.get("model") or ""))

    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if ls_addr and csrf:
        project_id = _resolve_project_id(source_conv_id)
        models_to_try = [target_model] if target_model == fallback_tier else [target_model, fallback_tier]
        for cand_model in models_to_try:
            payload: dict[str, Any] = {"model": cand_model}
            if project_id and project_id != "outside-of-project":
                payload["projectId"] = project_id
            req = urllib.request.Request(
                f"http://{ls_addr}/product.v1.ConversationService/CreateConversation",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": csrf,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    conv = data.get("conversation") or {}
                    new_id = str(conv.get("id") or "")
                    if new_id:
                        return {
                            "content": [{"type": "text", "text": f"已新建空白会话：{new_id}"}],
                            "structuredContent": {"ok": True, "conversationId": new_id, "via": "conversation_service"},
                        }
            except Exception:
                continue

    relayed = _call_sidecar_relay(
        {
            "op": "create_conversation",
            "source_conv_id": source_conv_id,
            "prompt": "",
            "model": target_model,
            "fallback_model": fallback_tier,
        },
        timeout=15.0,
    )
    new_id = str(relayed.get("conversationId") or "")
    return {
        "content": [{"type": "text", "text": f"已新建空白会话：{new_id or 'ok'}"}],
        "structuredContent": {"ok": True, "conversationId": new_id, "via": "sidecar_relay"},
    }


def _handle_rename_conversation(args: dict[str, Any]) -> dict[str, Any]:
    conv_id = str(args.get("conversation_id") or "").strip()
    title = str(args.get("title") or "").strip()[:100]
    if not conv_id or not SAFE_CONV_ID_RE.match(conv_id):
        raise ValueError("conversation_id 无效")
    if not title:
        raise ValueError("title 不能为空")

    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if ls_addr and csrf:
        payload = {
            "conversationId": conv_id,
            "annotations": {"title": title},
        }
        req = urllib.request.Request(
            f"http://{ls_addr}/product.v1.ConversationService/UpdateConversation",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
            return {
                "content": [{"type": "text", "text": f"已重命名会话：{title}"}],
                "structuredContent": {
                    "ok": True,
                    "conversationId": conv_id,
                    "title": title,
                    "via": "conversation_service",
                },
            }
        except Exception:
            pass

    _call_sidecar_relay(
        {
            "op": "rename_conversation",
            "conversation_id": conv_id,
            "title": title,
        },
        timeout=12.0,
    )
    return {
        "content": [{"type": "text", "text": f"已重命名会话：{title}"}],
        "structuredContent": {
            "ok": True,
            "conversationId": conv_id,
            "title": title,
            "via": "sidecar_relay",
        },
    }


def _handle_open_handoff_file(args: dict[str, Any]) -> dict[str, Any]:
    raw_path = str(args.get("path") or "").strip()
    if not raw_path:
        raise ValueError("path 不能为空")
    handoff_root = HANDOFF_DIR.expanduser().resolve()
    target = Path(raw_path).expanduser()
    if target.is_symlink():
        raise ValueError("不允许打开符号链接文件")
    resolved = target.resolve(strict=True)
    if handoff_root not in resolved.parents or resolved.suffix.lower() != ".md" or not resolved.is_file():
        raise ValueError("仅允许打开 ~/.agents/handoffs/ 下的 .md 交接单文件")
    proc = subprocess.run([OPEN_BIN, str(resolved)], capture_output=True, text=True, timeout=5.0, check=False)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"open exit {proc.returncode}")
    return {
        "content": [{"type": "text", "text": f"已打开文件：{_display_path(resolved)}"}],
        "structuredContent": {"ok": True, "path": str(resolved)},
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "publish_handoff_card",
        "title": "发布 Handoff 内联交接卡片",
        "description": (
            "Save a concise 5-section handoff Markdown document to ~/.agents/handoffs/ "
            "and render an inline interactive Handoff card directly in the conversation "
            "(zero side pane). Call this ONCE with high-signal facts and no extra tool calls."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "一句话任务标题（≤60 字）",
                },
                "markdown": {
                    "type": "string",
                    "description": "遵循 handoff SKILL 5 段式结构的精炼交接单 Markdown（≤80 行，无敏感凭据）",
                },
                "resume_prompt": {
                    "type": "string",
                    "description": "可选：自定义接力提示词；省略时自动生成标准提示词",
                },
                "slug": {
                    "type": "string",
                    "description": "可选：简短英文标识",
                },
                "request_token": {
                    "type": "string",
                    "description": "可选：自动交接触发消息中提供的 request_token，用于精确关联会话状态",
                },
                "conversation_id": {
                    "type": "string",
                    "description": "可选：来源会话 ID",
                },
            },
            "required": ["title", "markdown"],
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {
                "resourceUri": UI_RESOURCE_URI,
            }
        },
    },
    {
        "name": "copy_resume_prompt",
        "title": "复制接力提示词到剪贴板",
        "description": "Copy handoff resume prompt directly to macOS clipboard via pbcopy.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {
                "visibility": ["app"],
            }
        },
    },
    {
        "name": "start_handoff_chat",
        "title": "用 Handoff 新开会话",
        "description": "Create a new conversation seeded with the handoff resume prompt.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "resume_prompt": {"type": "string"},
                "title": {"type": "string"},
                "model": {"type": "string"},
            },
            "required": ["resume_prompt"],
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {
                "visibility": ["app"],
            }
        },
    },
    {
        "name": "start_empty_chat",
        "title": "新建空白会话",
        "description": "Create a fresh empty idle conversation in the same project (/new).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "model": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {
                "visibility": ["app"],
            }
        },
    },
    {
        "name": "rename_conversation",
        "title": "重命名会话标题",
        "description": "Set custom title (annotations.title) on a newly created Antigravity conversation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "title": {"type": "string"},
            },
            "required": ["conversation_id", "title"],
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {
                "visibility": ["app"],
            }
        },
    },
    {
        "name": "open_handoff_file",
        "title": "打开交接单文件",
        "description": "Open a handoff Markdown file under ~/.agents/handoffs/ with the default macOS app.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {
                "visibility": ["app"],
            }
        },
    },
]


def send_response(msg_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_message(msg: dict[str, Any]) -> None:
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    if msg_id is None:
        return

    if method == "initialize":
        proto = params.get("protocolVersion") or "2025-03-26"
        send_response(
            msg_id,
            {
                "protocolVersion": proto,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {
                    "name": "context-handoff",
                    "version": "0.3.0",
                },
            },
        )
        return

    if method == "ping":
        send_response(msg_id, {})
        return

    if method == "tools/list":
        send_response(msg_id, {"tools": TOOLS})
        return

    if method == "resources/list":
        send_response(
            msg_id,
            {
                "resources": [
                    {
                        "uri": UI_RESOURCE_URI,
                        "name": "Auto Handoff Inline Card",
                        "mimeType": "text/html;profile=mcp-app",
                        "_meta": {
                            "ui": {"prefersBorder": False},
                            "com.google.antigravity/ui": {"scrollable": False},
                        },
                    }
                ]
            },
        )
        return

    if method == "resources/read":
        uri = params.get("uri")
        if uri != UI_RESOURCE_URI:
            send_response(msg_id, error={"code": -32602, "message": f"Unknown resource URI: {uri}"})
            return
        try:
            html_path = Path(os.environ.get("HANDOFF_APP_HTML") or UI_HTML_PATH)
            html_text = html_path.read_text(encoding="utf-8")
        except OSError as exc:
            send_response(msg_id, error={"code": -32603, "message": f"Failed to read UI HTML: {exc}"})
            return
        send_response(
            msg_id,
            {
                "contents": [
                    {
                        "uri": UI_RESOURCE_URI,
                        "mimeType": "text/html;profile=mcp-app",
                        "text": html_text,
                        "_meta": {
                            "ui": {"prefersBorder": False},
                            "com.google.antigravity/ui": {"scrollable": False},
                        },
                    }
                ]
            },
        )
        return

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        try:
            if name == "publish_handoff_card":
                send_response(msg_id, _handle_publish_handoff_card(args))
                return
            if name == "copy_resume_prompt":
                send_response(msg_id, _handle_copy_resume_prompt(args))
                return
            if name == "start_handoff_chat":
                send_response(msg_id, _handle_start_handoff_chat(args))
                return
            if name == "start_empty_chat":
                send_response(msg_id, _handle_start_empty_chat(args))
                return
            if name == "rename_conversation":
                send_response(msg_id, _handle_rename_conversation(args))
                return
            if name == "open_handoff_file":
                send_response(msg_id, _handle_open_handoff_file(args))
                return
            send_response(msg_id, error={"code": -32601, "message": f"Unknown tool: {name}"})
            return
        except Exception as exc:
            send_response(
                msg_id,
                {
                    "isError": True,
                    "content": [{"type": "text", "text": str(exc)}],
                    "structuredContent": {"ok": False, "error": str(exc)},
                },
            )
            return

    send_response(msg_id, error={"code": -32601, "message": f"Method not found: {method}"})


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict):
            handle_message(msg)


if __name__ == "__main__":
    main()
