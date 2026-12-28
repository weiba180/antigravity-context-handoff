#!/usr/bin/env python3
"""Cross-agent unified context guard (Antigravity/Orca, Codex, Claude Code, TRAE).

Architecture:
  - Single core engine + per-model-family cache TTL policy (`cache_ttl_policy.json`,
    calibrated periodically from official baselines + local session history).
  - Antigravity PreInvocation blocks via a user-facing error, including over ACP;
    Stop tracks exact idle start & completed-turn watermark (fullyIdle aware).
  - Codex / Claude Code / TRAE UserPromptSubmit block via decision/reason;
    Stop / Interrupt track exact idle start & completed-turn watermark.
  - Advisory warnings use the host's display channel where available.

Behavior when prompt cache is likely expired AND context is large:
  1. First send: blocks before calling the model (0 token cost) and presents choices:
     if a verified same-session handoff file exists for the current activity version,
     surfaces its path + copyable resume prompt; plus /compact, handoff, /new, resend.
  2. Resend within `confirm_window_sec`: allows the turn through and enters
     cooldown so the user is not interrupted again during active work.
  3. Bypass rules (never blocked): subagents, structured workers, bots, automations,
     `/compact`, `/new`, `/clear`, `handoff`, or `CONTEXT_GUARD_MODE=off`.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat as stat_mod
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

HOOK_DIR = Path.home() / ".agents" / "hooks"
STATE_DIR = HOOK_DIR / ".state"
POLICY_PATH = HOOK_DIR / "cache_ttl_policy.json"
HANDOFF_DIR = Path.home() / ".agents" / "handoffs"

STATE_TTL_SEC = 7 * 86400
MAX_STATE_FILE_BYTES = 262144
STATE_LOCK_TIMEOUT_SEC = 1.5
ORCA_SESSION_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
AGY_APP_HASH_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)
ORCA_AGY_SESSIONS_ROOT = Path.home() / "Library" / "Application Support" / "orca" / "agy-sessions"
DEFAULT_CONFIRM_WINDOW_SEC = 600
DEFAULT_COOLDOWN_SEC = 600

# Fallback policy if cache_ttl_policy.json is missing or unreadable
FALLBACK_FAMILIES: dict[str, dict[str, Any]] = {
    "claude": {
        "display_name": "Anthropic Claude",
        "official_ttl_sec": 300,
        "auto_handoff_idle_sec": 270,
        "effective_block_idle_sec": 300,
        "min_tokens": 60000,
        "strategy": "strict",
    },
    "gemini-neon": {
        "display_name": "Gemini Neon / Carbon",
        "official_ttl_sec": 300,
        "auto_handoff_idle_sec": 900,
        "effective_block_idle_sec": 1800,
        "min_tokens": 80000,
        "strategy": "balanced",
    },
    "gemini-hydrogen": {
        "display_name": "Gemini Hydrogen / Helium",
        "official_ttl_sec": 300,
        "auto_handoff_idle_sec": 900,
        "effective_block_idle_sec": 1800,
        "min_tokens": 100000,
        "strategy": "balanced",
    },
    "openai-gpt": {
        "display_name": "OpenAI / GPT",
        "official_ttl_sec": 1800,
        "auto_handoff_idle_sec": 600,
        "effective_block_idle_sec": 900,
        "min_tokens": 100000,
        "strategy": "balanced",
    },
    "deepseek": {
        "display_name": "DeepSeek / Doubao / GLM",
        "official_ttl_sec": 3600,
        "auto_handoff_idle_sec": 2700,
        "effective_block_idle_sec": 3600,
        "min_tokens": 120000,
        "strategy": "relaxed",
    },
    "default": {
        "display_name": "默认模型",
        "official_ttl_sec": 900,
        "auto_handoff_idle_sec": 600,
        "effective_block_idle_sec": 900,
        "min_tokens": 100000,
        "strategy": "balanced",
    },
}

BYPASS_PROMPT_RE = re.compile(
    r"^\s*(/(?:compact|new|clear|reset|handoff)\b|handoff\b|执行\s*handoff|生成\s*handoff|交接单|做个?交接)",
    re.IGNORECASE,
)
PLAIN_SLASH_CMD_RE = re.compile(
    r"^\s*(?:压缩|压缩上下文|帮我压缩|compact|新建|新开|新开会话|清空|清空会话|new|clear)\s*[。！!？?]*$",
    re.IGNORECASE,
)
SHORT_CONTINUE_RE = re.compile(
    r"^\s*(?:继续|继续吧|继续执行|继续沿用|沿用|go|ok|yes|y|continue|proceed)\s*[。！!？?]*$",
    re.IGNORECASE,
)
NON_HUMAN_PROMPT_RE = re.compile(
    r"(?:You are working inside Orca, a multi-agent IDE\.\s*(?:You are a dispatched worker\.|Your task ID is:)|"
    r"Your coordinator's Orca session ID is:\s*orca_session_id:|"
    r"Your task ID is:\s*task_[A-Za-z0-9_-]+|"
    r"────\s*From:.*(?:\(worker_done\)|\(escalation\)|\[Agent mail\.)|"
    r"\[Agent mail\.\s+Status never wakes:|"
    r"\[Orca:\s*(?:Wait|Automation)\b|"
    r"Scheduled\s+Orca\s+automation|"
    r"这是\s*Orca\s*定时触发的)",
    re.DOTALL | re.IGNORECASE,
)
NON_HUMAN_ENV_KEYS = (
    "ORCA_BOT_TOOLS_TOKEN",
    "ORCA_TASK_ID",
    "ORCA_DISPATCH_ID",
    "ORCA_AUTOMATION_ID",
    "ORCA_AUTOMATION_RUN_ID",
)
AUTO_HANDOFF_IDLE_SEC = 600
DESKTOP_AUTO_HANDOFF_IDLE_SEC = 600
MIN_AUTO_HANDOFF_IDLE_SEC = 5
MAX_AUTO_HANDOFF_IDLE_SEC = 7200
AUTO_HANDOFF_POST_TERMINATE = os.environ.get("AUTO_HANDOFF_POST_TERMINATE", "1").strip() != "0"
# Default guard mode: "passive" disables pre-turn blocking/warnings across all agents
# while keeping idle tracking, 4m30s Auto-Handoff card lifecycle, and post-compact recovery active.
# Set CONTEXT_GUARD_MODE=block (or warn) to re-enable interception.
DEFAULT_CONTEXT_GUARD_MODE = "passive"
SECRET_REDACT_RE = re.compile(
    r"(?i)(\b(?:bearer|token|api[_-]?key|csrf[_-]?token|secret|password|authorization)\b\s*[:=]\s*['\"]?)"
    r"([^\s'\",;]{6,})"
    r"|\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{16,}|AKIA[0-9A-Z]{16})\b"
)
META_BLOCK_RE = re.compile(r"<!--\s*auto-handoff-meta\s*\n(.*?)\n-->", re.DOTALL)


def redact_secrets(text: str) -> str:
    if not text:
        return ""

    def _repl(m: re.Match[str]) -> str:
        if m.group(1):
            return f"{m.group(1)}<REDACTED>"
        return "<REDACTED>"

    return SECRET_REDACT_RE.sub(_repl, text)


def normalize_cwd(cwd: str | None) -> str:
    if not cwd:
        return ""
    try:
        return str(Path(cwd).expanduser().resolve())
    except Exception:
        return os.path.normpath(os.path.expanduser(str(cwd)))


CODEX_META_MAX_BYTES = 262144  # 256 KiB bounded read cap (real session_meta ~27 KiB)
CODEX_HUMAN_SOURCES = frozenset({"cli", "vscode"})
CODEX_SOURCE_STR_RE = re.compile(r'"source"\s*:\s*"([^"\\]{1,64})"')
CODEX_SOURCE_OBJ_RE = re.compile(r'"source"\s*:\s*\{[^\}]{0,512}"subagent"', re.IGNORECASE)
CODEX_ORIGINATOR_RE = re.compile(r'"originator"\s*:\s*"([^"\\]{1,64})"')


def inspect_codex_session_source(transcript_path: str | None) -> tuple[str, str]:
    """Bounded read of Codex rollout line 1 to inspect session_meta.source.

    Returns `(status, detail)`:
      - `("human", "cli"|"vscode")`: verified interactive user session
      - `("non_human", "<reason>")`: exec/subagent or oversized/missing/invalid meta (fail-safe)
      - `("absent", "")`: transcript path missing or empty/unflushed (do not enter human branch, do not latch)
    """
    if not transcript_path:
        return "absent", ""
    try:
        p = Path(transcript_path).expanduser()
        if not p.is_file():
            return "absent", ""
        st = p.stat()
        if st.st_size <= 0:
            return "absent", ""
        with p.open("rb") as f:
            raw_bytes = f.readline(CODEX_META_MAX_BYTES + 1)
    except Exception:
        return "non_human", "read_error"

    if not raw_bytes:
        return "absent", ""

    truncated = len(raw_bytes) > CODEX_META_MAX_BYTES and not raw_bytes.endswith(b"\n")
    text = raw_bytes[:CODEX_META_MAX_BYTES].decode("utf-8", errors="ignore")

    if not truncated:
        try:
            obj = json.loads(text)
            if not isinstance(obj, dict) or obj.get("type") != "session_meta":
                return "non_human", "missing_session_meta"
            pl = obj.get("payload")
            if not isinstance(pl, dict):
                return "non_human", "missing_payload"
            orig = str(pl.get("originator") or "").strip().lower()
            src = pl.get("source")
            if isinstance(src, str):
                src_l = src.strip().lower()
                if not src_l:
                    return "non_human", "missing_source"
                if src_l == "exec" or "subagent" in src_l or orig == "codex_exec":
                    return "non_human", src_l or orig
                if src_l in CODEX_HUMAN_SOURCES:
                    return "human", src_l
                return "non_human", f"unknown_source:{src_l[:32]}"
            if isinstance(src, dict):
                src_s = json.dumps(src, ensure_ascii=False, sort_keys=True).lower()
                return "non_human", src_s[:48]
            return "non_human", "missing_source"
        except Exception:
            return "non_human", "invalid_json"

    # Line 1 exceeded CODEX_META_MAX_BYTES: inspect bounded prefix only (originator/source
    # precede base_instructions in Codex rollouts). If still undetermined, fail-safe non_human.
    prefix = text[:8192]
    if '"type"' not in prefix or '"session_meta"' not in prefix:
        return "non_human", "oversized_no_session_meta"
    if CODEX_SOURCE_OBJ_RE.search(prefix):
        return "non_human", "oversized_subagent"
    m_orig = CODEX_ORIGINATOR_RE.search(prefix)
    orig = m_orig.group(1).strip().lower() if m_orig else ""
    m_src = CODEX_SOURCE_STR_RE.search(prefix)
    if m_src:
        src_l = m_src.group(1).strip().lower()
        if src_l == "exec" or "subagent" in src_l or orig == "codex_exec":
            return "non_human", f"oversized:{src_l or orig}"
        if src_l in CODEX_HUMAN_SOURCES:
            return "human", src_l
        return "non_human", f"oversized_unknown:{src_l[:32]}"
    return "non_human", "oversized_missing_source"


def classify_session_origin(
    agent: str,
    payload: dict[str, Any],
    cwd: str | None,
    user_prompt: str,
    transcript_path: str | None,
    state: dict[str, Any],
) -> tuple[bool, str]:
    """Unified human-session classifier shared by Context Guard and auto-handoff.

    Returns `(is_human_session, reason)`. Once latched as non-human in `state`,
    stays non-human for the lifetime of the session to avoid Stop-hook drift.
    Note: AUTO_HANDOFF_DISABLED only disables auto-handoff eligibility; it never
    marks a human session as non-human or bypasses Context Guard interception.
    """
    if state.get("is_human_session") is False:
        return False, str(state.get("non_human_reason") or "latched_non_human")

    for k in NON_HUMAN_ENV_KEYS:
        if os.environ.get(k):
            return False, f"env:{k}"

    term_handle = os.environ.get("ORCA_TERMINAL_HANDLE", "")
    if term_handle.startswith("structworker_"):
        return False, "env:ORCA_TERMINAL_HANDLE:structworker"

    if (
        payload.get("parentConversationId")
        or payload.get("parent_conversation_id")
        or payload.get("parent_session_id")
    ):
        return False, "payload:parent_conversation"

    if payload.get("agent_id"):
        return False, "payload:agent_id"

    conv_id = str(payload.get("conversationId") or payload.get("conversation_id") or "").strip()
    root_conv_id = str(payload.get("rootConversationId") or payload.get("root_conversation_id") or "").strip()
    if conv_id and root_conv_id and root_conv_id != conv_id:
        return False, "payload:root_conversation_mismatch"

    if cwd:
        try:
            bots_root = (Path.home() / ".orca" / "bots").resolve()
            cwd_path = Path(cwd).expanduser().resolve()
            if cwd_path == bots_root or bots_root in cwd_path.parents:
                return False, "cwd:orca_bots"
        except Exception:
            pass

    if user_prompt and NON_HUMAN_PROMPT_RE.search(user_prompt):
        return False, "prompt:non_human_preamble"

    if agent == "codex":
        meta_status, meta_detail = inspect_codex_session_source(transcript_path)
        if meta_status == "absent":
            return False, "codex_meta:absent_unlatched"
        if meta_status != "human":
            return False, f"codex_source:{meta_detail[:48]}"

    return True, "human"


def is_non_human_turn(cwd: str | None, user_prompt: str) -> bool:
    is_human, _ = classify_session_origin("default", {}, cwd, user_prompt, None, {})
    return not is_human


def session_handoff_path(agent: str, session_key: str) -> Path:
    short_hash = hashlib.sha256(session_key.encode("utf-8", "ignore")).hexdigest()[:12]
    safe_agent = re.sub(r"[^a-z0-9_-]+", "", agent.lower()) or "agent"
    return HANDOFF_DIR / f"auto-{safe_agent}-{short_hash}.md"


def parse_handoff_meta(path: Path) -> dict[str, str]:
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:2048]
    except Exception:
        return {}
    m = META_BLOCK_RE.search(head)
    if not m:
        return {}
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        meta[k.strip()] = v.strip()
    return meta


def resolve_session_handoff(
    state: dict[str, Any],
    session_key: str,
    cwd: str | None,
) -> dict[str, Any] | None:
    """Verify and return the strictly same-session handoff descriptor (4-way check)."""
    rec = state.get("auto_handoff")
    if not isinstance(rec, dict):
        return None
    raw_path = str(rec.get("path") or "").strip()
    if not raw_path:
        return None
    try:
        handoff_root = HANDOFF_DIR.expanduser().resolve()
        target = Path(raw_path).expanduser().resolve()
        if not target.is_file() or handoff_root not in target.parents:
            return None
    except Exception:
        return None

    meta = parse_handoff_meta(target)
    if meta.get("session_key") != session_key:
        return None

    cur_cwd = normalize_cwd(cwd)
    meta_cwd = normalize_cwd(meta.get("cwd"))
    if cur_cwd and meta_cwd and cur_cwd != meta_cwd:
        return None

    expected_wm = str(state.get("last_completed_watermark") or "").strip()
    file_wm = str(meta.get("watermark") or rec.get("watermark") or "").strip()
    expected_seq = int(state.get("last_completed_turn_seq") or 0)
    try:
        file_seq = int(meta.get("turn_seq") or rec.get("turn_seq") or 0)
    except Exception:
        file_seq = 0

    if not expected_wm or not file_wm or file_wm != expected_wm:
        return None
    if expected_seq > 0 and file_seq > 0 and file_seq != expected_seq:
        return None

    return {
        "path": str(target),
        "filename": target.name,
        "generated_at": str(meta.get("generated_at") or rec.get("generated_at") or ""),
        "mode": str(meta.get("mode") or rec.get("mode") or "auto"),
        "watermark": file_wm,
    }


def build_resume_prompt(handoff_path: str) -> str:
    return (
        f"请仅读取 `{handoff_path}` 以装载前序上下文并记住其中的负向约束。"
        "本轮先不要读取其他文件、不要执行命令、不要修改文件，也不要自动开始「下一步」；"
        "读完后只用 2–3 句话简要确认已承接的核心背景，然后等待我告知本次想做什么。"
    )


def safe_session_key(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw.strip())
    if len(cleaned) <= 64 and cleaned:
        return cleaned
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:32]


def _is_no_symlink_path(target: Path) -> bool:
    try:
        if not target.is_absolute():
            return False
        cur = Path(target.anchor)
        if cur.is_symlink():
            return False
        for part in target.parts[1:]:
            cur = cur / part
            if cur.is_symlink():
                return False
        return str(target.resolve(strict=True)) == os.path.normpath(str(target))
    except Exception:
        return False


def detect_trusted_orca_identity(
    agent: str,
    session_id: str,
    transcript_path: str | None,
) -> dict[str, Any] | None:
    """Detect verifiable per-session Orca structured chat identity.

    Currently proven ONLY for dedicated per-session Antigravity (`agy acp`) chats.
    Codex structured chats run under `codex-shared-server`, which strips per-session
    ORCA_AGENT_SESSION_ID from the shared server process env, so Codex is never
    marked trusted by path or global ORCA_* env alone.
    """
    if agent != "antigravity":
        return None
    if os.environ.get("ORCA_STRUCTURED_SESSION", "").strip() != "1":
        return None
    if os.environ.get("ORCA_SHARED_TOOL_PROCESS_PROVIDER", "").strip():
        return None
    orca_sid = os.environ.get("ORCA_AGENT_SESSION_ID", "").strip()
    if not ORCA_SESSION_UUID_RE.match(orca_sid):
        return None
    if not session_id or not transcript_path:
        return None
    try:
        tx_p = Path(transcript_path)
        root_p = ORCA_AGY_SESSIONS_ROOT
        if not _is_no_symlink_path(root_p) or not _is_no_symlink_path(tx_p):
            return None
        if not tx_p.is_file():
            return None
        rel_parts = tx_p.relative_to(root_p).parts
        if (
            len(rel_parts) != 6
            or not AGY_APP_HASH_RE.match(rel_parts[0])
            or rel_parts[1] != "brain"
            or rel_parts[2] != session_id
            or rel_parts[3] != ".system_generated"
            or rel_parts[4] != "logs"
            or rel_parts[5] not in ("transcript_full.jsonl", "transcript.jsonl")
        ):
            return None
    except Exception:
        return None
    return {
        "orca_surface": "orca_chat",
        "orca_structured_session": True,
        "orca_session_id": orca_sid,
        "orca_identity_source": "antigravity_dedicated_acp_env",
    }


def apply_trusted_orca_identity(
    state: dict[str, Any],
    identity: dict[str, Any] | None,
) -> None:
    if state.get("orca_identity_conflict") is True:
        state["orca_structured_session"] = False
        state["orca_session_id"] = ""
        state["orca_surface"] = "conflict"
        state["orca_identity_source"] = ""
        state["handoff_eligible"] = False
        state["handoff_due_ts"] = 0
        return

    prev_sid = str(state.get("orca_session_id") or "").strip()
    if not identity:
        # Record non-Orca-ACP surfaces without wiping handoff eligibility for
        # Antigravity Desktop/CLI, Codex (Orca/native), or Claude human sessions.
        if prev_sid or state.get("orca_structured_session") is True:
            state["orca_identity_conflict"] = True
            state["orca_surface"] = "conflict"
            state["handoff_eligible"] = False
            state["handoff_due_ts"] = 0
        else:
            state["orca_surface"] = "non_orca_acp"
        state["orca_structured_session"] = False
        state["orca_session_id"] = ""
        state["orca_identity_source"] = ""
        return

    if prev_sid and prev_sid != identity["orca_session_id"]:
        state["orca_identity_conflict"] = True
        state["orca_structured_session"] = False
        state["orca_session_id"] = ""
        state["orca_surface"] = "conflict"
        state["orca_identity_source"] = ""
        state["handoff_eligible"] = False
        state["handoff_due_ts"] = 0
        return

    state["orca_surface"] = identity["orca_surface"]
    state["orca_structured_session"] = True
    state["orca_session_id"] = identity["orca_session_id"]
    state["orca_identity_source"] = identity["orca_identity_source"]


@contextmanager
def session_state_lock(session_key: str) -> Iterator[bool]:
    """Acquire inode-verified per-session flock shared with auto-handoff.py.

    Callers MUST check the yielded `locked` boolean and MUST NOT write state when False.
    """
    fd: int | None = None
    locked = False
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if STATE_DIR.is_symlink():
            yield False
            return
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
                fd = None
                yield False
                return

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
                fd = None
                yield False
                return

            # Verify lock_path still refers to the exact same inode we locked.
            try:
                st_path = os.lstat(str(lock_path))
                if (
                    stat_mod.S_ISREG(st_path.st_mode)
                    and st_path.st_dev == st_fd.st_dev
                    and st_path.st_ino == st_fd.st_ino
                ):
                    locked = True
                    break
            except OSError:
                pass

            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except Exception:
                pass
            os.close(fd)
            fd = None
            if time.monotonic() >= deadline:
                yield False
                return
            time.sleep(0.01)

        yield True
    except Exception:
        yield False
    finally:
        if fd is not None:
            if locked:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except Exception:
                    pass
            try:
                os.close(fd)
            except Exception:
                pass


def load_state_with_status(path: Path) -> tuple[dict[str, Any] | None, str]:
    """Read state JSON safely, distinguishing missing from corrupted/unsafe files."""
    fd: int | None = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(path), flags)
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            return None, "error:not_regular_file"
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None, "error:unexpected_owner"
        if (st.st_mode & 0o022) != 0:
            return None, "error:group_or_world_writable"
        if st.st_size <= 0:
            return None, "error:empty"
        if st.st_size > MAX_STATE_FILE_BYTES:
            return None, "error:too_large"
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = os.read(fd, 16384)
            if not buf:
                break
            total += len(buf)
            if total > MAX_STATE_FILE_BYTES:
                return None, "error:grew_past_limit"
            chunks.append(buf)
        parsed = json.loads(b"".join(chunks).decode("utf-8"))
        if not isinstance(parsed, dict):
            return None, "error:not_object"
        return parsed, "ok"
    except FileNotFoundError:
        return {}, "missing"
    except Exception as exc:
        return None, f"error:{type(exc).__name__}"
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass


def load_json_file(path: Path) -> dict[str, Any]:
    data, status = load_state_with_status(path)
    return data if status == "ok" and isinstance(data, dict) else {}


def save_json_file(path: Path, data: dict[str, Any]) -> bool:
    tmp_path: Path | None = None
    fd: int | None = None
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if STATE_DIR.is_symlink() or path.is_symlink():
            return False
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        tmp_path = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{secrets.token_hex(4)}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp_path), flags, 0o600)
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short_write")
            view = view[written:]
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(tmp_path, path)
        tmp_path = None
        return True
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
        return False


def maybe_prune_old_state(now: float) -> None:
    try:
        marker = STATE_DIR / ".last_prune"
        if marker.exists() and now - marker.stat().st_mtime < 86400:
            return
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        for p in STATE_DIR.iterdir():
            name = p.name
            if name.startswith(".") or name.endswith(".lock") or ".tmp." in name:
                continue
            try:
                st = p.lstat()
                if not stat_mod.S_ISREG(st.st_mode):
                    continue
                if now - st.st_mtime > STATE_TTL_SEC:
                    p.unlink(missing_ok=True)
            except Exception:
                pass
        marker.touch()
    except Exception:
        pass


def classify_model(model_name: str | None) -> str:
    ml = (model_name or "").strip().lower()
    if not ml:
        return "default"
    if "claude" in ml or "sonnet" in ml or "opus" in ml or "haiku" in ml:
        return "claude"
    if any(k in ml for k in ("neon", "carbon", "orchestrator", "pro")):
        if "gpt" not in ml:
            return "gemini-neon"
    if any(k in ml for k in ("hydrogen", "helium", "flash", "gemini")):
        return "gemini-hydrogen"
    if any(k in ml for k in ("gpt", "codex", "o1", "o3", "o4")):
        return "openai-gpt"
    if any(k in ml for k in ("deepseek", "doubao", "glm", "kimi", "qwen")):
        return "deepseek"
    return "default"


def load_policy() -> dict[str, Any]:
    data = load_json_file(POLICY_PATH)
    if not data or not isinstance(data.get("families"), dict):
        return {
            "auto_handoff": {"enabled": True, "idle_sec": None},
            "confirm_window_sec": DEFAULT_CONFIRM_WINDOW_SEC,
            "cooldown_sec": DEFAULT_COOLDOWN_SEC,
            "families": FALLBACK_FAMILIES,
            "user_overrides": {},
        }
    if not isinstance(data.get("auto_handoff"), dict):
        data["auto_handoff"] = {"enabled": True, "idle_sec": None}
    return data


def resolve_model_policy(policy: dict[str, Any], model_name: str | None) -> tuple[str, dict[str, Any]]:
    fam = classify_model(model_name)
    # Start from built-in defaults so missing fields in user policy cleanly inherit defaults
    cfg = dict(FALLBACK_FAMILIES.get(fam) or FALLBACK_FAMILIES["default"])
    families = policy.get("families")
    if isinstance(families, dict):
        fam_cfg = families.get(fam) or families.get("default")
        if isinstance(fam_cfg, dict):
            cfg.update(fam_cfg)

    overrides = policy.get("user_overrides") or {}
    for key in (fam, (model_name or "").strip()):
        if key and isinstance(overrides.get(key), dict):
            cfg.update(overrides[key])

    # Optional env overrides for quick tuning
    if os.environ.get("CONTEXT_GUARD_IDLE_SEC"):
        try:
            cfg["effective_block_idle_sec"] = int(os.environ["CONTEXT_GUARD_IDLE_SEC"])
        except Exception:
            pass
    if os.environ.get("CONTEXT_GUARD_MIN_TOKENS"):
        try:
            cfg["min_tokens"] = int(os.environ["CONTEXT_GUARD_MIN_TOKENS"])
        except Exception:
            pass
    return fam, cfg


def _parse_iso_ts(raw: str) -> float | None:
    try:
        norm = raw.replace("Z", "+00:00")
        norm = re.sub(
            r"\.(\d+)(?=[+-]\d{2}:\d{2}$|$)",
            lambda m: "." + m.group(1)[:6].ljust(6, "0"),
            norm,
        )
        return datetime.fromisoformat(norm).timestamp()
    except Exception:
        return None


def inspect_transcript(transcript_path: str | None) -> dict[str, Any]:
    """Read tail (<=96KB) of transcript to extract tokens, checkpoint, model, size, step, and last activity ts."""
    res: dict[str, Any] = {
        "tokens": 0,
        "checkpoint_id": 0,
        "model": "",
        "prev_activity_ts": 0.0,
        "file_size": 0,
        "mtime": 0.0,
        "last_step_index": 0,
        "last_planner_step_index": -1,
        "last_user_prompt": "",
    }
    if not transcript_path:
        return res
    p = Path(transcript_path).expanduser()
    try:
        st = p.stat()
    except Exception:
        return res

    file_size = st.st_size
    res["file_size"] = file_size
    res["mtime"] = float(st.st_mtime)
    if file_size <= 0:
        return res

    tail_bytes = min(file_size, 98304)
    try:
        with p.open("rb") as f:
            if file_size > tail_bytes:
                f.seek(file_size - tail_bytes)
            chunk = f.read(tail_bytes).decode("utf-8", errors="ignore")
    except Exception:
        res["tokens"] = int(file_size / 4)
        res["prev_activity_ts"] = float(st.st_mtime)
        return res

    lines = chunk.splitlines()
    latest_cp_id = 0
    last_cp_pos = -1

    for idx, line in enumerate(lines):
        if '"CHECKPOINT"' in line or '"type":"CHECKPOINT"' in line or '"type": "CHECKPOINT"' in line:
            last_cp_pos = idx
            m_step = re.search(r'"step_index"\s*:\s*(\d+)', line)
            latest_cp_id = int(m_step.group(1)) if m_step else file_size

    search_lines = lines[last_cp_pos + 1 :] if last_cp_pos >= 0 else lines

    latest_tokens = 0
    detected_model = ""
    last_step_index = 0
    last_planner_step_index = -1
    last_user_prompt = ""
    # Collect recent timestamps; skip the very last line if it is the brand-new user prompt just appended
    recent_ts: list[float] = []

    for line in reversed(search_lines):
        if last_step_index <= 0:
            m_si = re.search(r'"step_index"\s*:\s*(\d+)', line)
            if m_si:
                last_step_index = int(m_si.group(1))
        if last_planner_step_index < 0 and '"PLANNER_RESPONSE"' in line:
            m_psi = re.search(r'"step_index"\s*:\s*(\d+)', line)
            if m_psi:
                last_planner_step_index = int(m_psi.group(1))
        if not last_user_prompt and '"USER_INPUT"' in line:
            try:
                uobj = json.loads(line)
                if isinstance(uobj, dict) and uobj.get("type") == "USER_INPUT":
                    ucontent = str(uobj.get("content") or "")
                    m_ur = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", ucontent, re.DOTALL)
                    extracted = (m_ur.group(1) if m_ur else ucontent).strip()
                    if extracted:
                        last_user_prompt = extracted
            except Exception:
                pass
        if not detected_model:
            m_mod = re.search(r'"(?:model|model_name|modelName|modelLabel)"\s*:\s*"([^"]{3,80})"', line)
            if m_mod:
                detected_model = m_mod.group(1)

        if latest_tokens <= 0:
            m_in = re.search(r'"input_tokens"\s*:\s*(\d+)', line)
            if m_in:
                in_tok = int(m_in.group(1))
                m_cr = re.search(r'"(?:cache_read_tokens|cached_input_tokens|cache_read_input_tokens)"\s*:\s*(\d+)', line)
                cr_tok = int(m_cr.group(1)) if m_cr else 0
                latest_tokens = in_tok + cr_tok if cr_tok > in_tok else max(in_tok, cr_tok)
            else:
                m_ctx = re.search(r'"last_token_usage"\s*:\s*\{[^}]*"input_tokens"\s*:\s*(\d+)', line)
                if m_ctx:
                    latest_tokens = int(m_ctx.group(1))
                else:
                    m_tot = re.search(r'"total_tokens"\s*:\s*(\d+)', line)
                    if m_tot:
                        latest_tokens = int(m_tot.group(1))

        if len(recent_ts) < 3:
            m_ts = re.search(r'"(?:timestamp|created_at|createdAt)"\s*:\s*"(\d{4}-\d{2}-\d{2}T[^"]+)"', line)
            if m_ts:
                parsed = _parse_iso_ts(m_ts.group(1))
                if parsed:
                    recent_ts.append(parsed)

        if (
            latest_tokens > 0
            and detected_model
            and len(recent_ts) >= 2
            and last_planner_step_index >= 0
            and last_user_prompt
        ):
            break

    if latest_tokens <= 0:
        latest_tokens = 15000 if last_cp_pos >= 0 else int(file_size / 4)

    # Pick previous turn timestamp (prefer one that is >5s old, so a just-appended user prompt doesn't zero out idle_sec)
    now = time.time()
    prev_ts = 0.0
    for ts in recent_ts:
        if now - ts > 5.0:
            prev_ts = ts
            break
    if prev_ts <= 0 and now - st.st_mtime > 5.0:
        prev_ts = float(st.st_mtime)

    res["tokens"] = latest_tokens
    res["checkpoint_id"] = latest_cp_id
    res["model"] = detected_model
    res["prev_activity_ts"] = prev_ts
    res["last_step_index"] = last_step_index
    res["last_planner_step_index"] = last_planner_step_index
    res["last_user_prompt"] = last_user_prompt
    return res


def collect_workspace_snapshot(
    cwd: str | None,
    session_handoff: dict[str, Any] | None = None,
) -> str:
    parts: list[str] = []
    if cwd:
        parts.append(f"- 工作目录: `{cwd}`")
        try:
            res_root = subprocess.run(
                ["git", "-C", cwd, "rev-parse", "--is-inside-work-tree"],
                capture_output=True,
                text=True,
                timeout=1.2,
            )
            if res_root.returncode == 0 and res_root.stdout.strip() == "true":
                br = subprocess.run(
                    ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=1.2,
                ).stdout.strip()
                st = subprocess.run(
                    ["git", "-C", cwd, "status", "--short"],
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                ).stdout.splitlines()
                parts.append(f"- Git 分支: `{br}`")
                if st:
                    shown = st[:12]
                    suffix = f" ...（共 {len(st)} 项）" if len(st) > 12 else ""
                    parts.append(
                        "- 当前工作区改动:\n"
                        + "\n".join(f"  - `{l}`" for l in shown)
                        + (f"\n  - {suffix}" if suffix else "")
                    )
                else:
                    parts.append("- 当前工作区: clean")
        except Exception:
            pass

    if session_handoff and session_handoff.get("path"):
        parts.append(f"- 本会话交接单: `{session_handoff['path']}`")

    return "\n".join(parts)


def emit_json(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    sys.stdout.flush()


# --- Thin Agent Output Adapters ---

def detect_surface(agent: str, payload: dict[str, Any]) -> str:
    if os.environ.get("ORCA_STRUCTURED_SESSION"):
        return "orca_chat"
    if agent == "antigravity":
        paths = [
            Path(value).expanduser()
            for key in ("transcriptPath", "artifactDirectoryPath", "transcript_path")
            if isinstance(value := payload.get(key), str) and value
        ]
        if any(
            ("orca", "agy-sessions") in zip(path.parts, path.parts[1:])
            for path in paths
        ):
            return "orca_chat"
    if os.environ.get("ORCA_PANE_KEY"):
        return "orca_terminal"
    if agent == "antigravity":
        for name, surface in (("antigravity-cli", "cli"), ("antigravity", "desktop")):
            root = Path.home() / ".gemini" / name
            if any(root in path.parents for path in paths):
                return surface
    return "native"


PUSH_CARD_PROMPT_PREFIX = "⏱️ 空闲已满"


def emit_block(agent: str, surface: str, message: str) -> None:
    if agent == "antigravity":
        if surface == "desktop":
            # Antigravity Desktop renders metadata.user_markdown inline as rich Markdown
            # (with copyable code blocks, file:// links, and sidecar:// pills) without
            # sending anything to the model, and terminates cleanly before invocation.
            emit_json(
                {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": "",
                                "metadata": {"user_markdown": message},
                            }
                        }
                    ],
                    "terminationBehavior": "terminate",
                }
            )
            return
        # agy ACP / CLI forwards user-visible ERROR_MESSAGE steps as agent text,
        # but does not forward systemMessage metadata.user_markdown.
        emit_json(
            {
                "injectSteps": [{"errorMessage": {"userMessage": message}}],
                "terminationBehavior": "terminate",
            }
        )
        return
    emit_json({"decision": "block", "reason": message})


def emit_prompt_context(message: str) -> None:
    emit_json(
        {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": message,
            }
        }
    )


def emit_warning(agent: str, surface: str, message: str) -> None:
    # An errorMessage also marks the agy turn as errored. For advisory-only
    # warnings on hosts without a visible warning channel, use normal reply text.
    reply_instruction = (
        "仅在紧接此提醒的本轮回复开头显示以下文字，之后正常回答用户；后续回合不要重复：\n"
        f"{message}"
    )
    if agent == "antigravity" and surface == "desktop":
        emit_json(
            {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": "",
                            "metadata": {"user_markdown": message},
                        }
                    }
                ]
            }
        )
    elif agent == "antigravity":
        emit_json(
            {
                "injectSteps": [{"systemMessage": {"systemMessage": reply_instruction}}],
            }
        )
    elif agent == "codex" and surface == "orca_chat":
        # Orca surfaces blocked/stopped hook runs, not ordinary hook warnings.
        emit_prompt_context(reply_instruction)
    else:
        emit_json({"systemMessage": message})


def emit_post_compact(agent: str, recovery_msg: str) -> None:
    if agent == "antigravity":
        emit_json(
            {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": recovery_msg,
                        }
                    }
                ]
            }
        )
        return
    emit_json(
        {
            "hookSpecificOutput": {
                "hookEventName": "PostCompact",
                "additionalContext": recovery_msg,
            }
        }
    )


def emit_stop_noop(agent: str) -> None:
    if agent == "antigravity":
        emit_json({"decision": ""})
        return
    emit_json({})


# --- Core Handlers ---

def handle_pre_compact(session_key: str, cwd: str | None) -> None:
    state = load_json_file(STATE_DIR / f"{session_key}.json")
    session_handoff = resolve_session_handoff(state, session_key, cwd)
    snap = collect_workspace_snapshot(cwd, session_handoff=session_handoff)
    if snap:
        snap_path = STATE_DIR / f"{session_key}.compact-snapshot.md"
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            snap_path.write_text(snap, encoding="utf-8")
        except Exception:
            pass
    emit_json({})


def handle_post_compact(agent: str, session_key: str, cwd: str | None) -> None:
    snap_path = STATE_DIR / f"{session_key}.compact-snapshot.md"
    snap = ""
    try:
        if snap_path.exists():
            snap = snap_path.read_text(encoding="utf-8").strip()
            snap_path.unlink(missing_ok=True)
    except Exception:
        pass
    if not snap:
        state = load_json_file(STATE_DIR / f"{session_key}.json")
        session_handoff = resolve_session_handoff(state, session_key, cwd)
        snap = collect_workspace_snapshot(cwd, session_handoff=session_handoff)

    msg = (
        "[Context Guard · 压缩后现场恢复]\n"
        "会话刚刚完成压缩。继续行动前请务必核对：1) 用户此前的负向约束（禁止项/边界）未被遗忘；"
        "2) 以下真实磁盘现场与当前任务断点一致：\n"
        f"{snap}"
    )
    emit_post_compact(agent, msg)


def build_short_handoff_cmd(handoff_path: str) -> str:
    home_str = str(Path.home())
    display_path = handoff_path
    if handoff_path.startswith(home_str + "/"):
        display_path = "~/" + handoff_path[len(home_str) + 1 :]
    return f"请读取 {display_path} 核对现场并继续"


def build_auto_handoff_card(
    model_display: str,
    model_raw: str,
    idle_min: int,
    tok_k: int,
    handoff_path: str,
    generated_at: str = "",
) -> str:
    model_short = model_display or model_raw or "当前模型"
    fname = Path(handoff_path).name if handoff_path else "handoff.md"
    short_cmd = build_short_handoff_cmd(handoff_path)
    time_part = f" · `{generated_at[11:16]}`" if len(generated_at) >= 16 else ""
    return (
        f"> [!TIP]\n"
        f"> **Auto Handoff 已自动落盘**（0 Token · 空闲 `{idle_min}m` · `~{tok_k}k tokens` · `{model_short}`{time_part}）  \n"
        f"> 交接单：[{fname}](file://{handoff_path}) · **直接发消息继续将不再拦停**\n\n"
        f"**新开会话接力（推荐 · 点右上角一键复制）：**\n"
        f"```text\n{short_cmd}\n```\n\n"
        f"| 其他操作 | 指令 / 方式 |\n"
        f"|---|---|\n"
        f"| **压缩当前上下文** | 输入 `/compact` |\n"
        f"| **清空直接新开** | 输入 `/new` |\n"
        f"| **继续当前对话** | 直接发消息即可（不再拦停） |"
    )


def ensure_block_handoff(
    session_key: str,
    state_path: Path,
    cwd: str | None,
) -> dict[str, Any] | None:
    """Best-effort 0-token on-demand handoff write when a Desktop fallback block fires."""
    writer = HOOK_DIR / "auto-handoff.py"
    if not writer.is_file():
        return None
    try:
        subprocess.run(
            [
                "/usr/bin/python3",
                "-B",
                str(writer),
                "--session-key",
                session_key,
                "--require-idle-sec",
                "0",
                "--force-ignore-tokens",
            ],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
    except Exception:
        return None
    refreshed, _ = load_state_with_status(state_path)
    if not isinstance(refreshed, dict):
        return None
    return resolve_session_handoff(refreshed, session_key, cwd)


def build_block_message(
    agent: str,
    surface: str,
    model_display: str,
    model_raw: str,
    idle_min: int,
    tok_k: int,
    ttl_min: int,
    strategy_note: str,
    confirm_sec: int,
    session_handoff: dict[str, Any] | None = None,
) -> str:
    confirm_min = max(1, confirm_sec // 60)
    model_short = model_display or model_raw or "当前模型"
    if agent == "antigravity" and surface == "desktop":
        if session_handoff and session_handoff.get("path"):
            hpath = str(session_handoff["path"])
            fname = Path(hpath).name
            gen_at = str(session_handoff.get("generated_at") or "")
            time_part = f"（`{gen_at[11:16]}`）" if len(gen_at) >= 16 else ""
            short_cmd = build_short_handoff_cmd(hpath)
            return (
                f"> [!TIP]\n"
                f"> **🛡️ Context Guard · 已 0 Token 拦停**（空闲 `{idle_min}m / {ttl_min}m` · `~{tok_k}k tokens` · `{model_short}`）  \n"
                f"> 交接单：[{fname}](file://{hpath}){time_part}\n\n"
                f"**新开会话接力（推荐 · 点右上角一键复制）：**\n"
                f"```text\n{short_cmd}\n```\n\n"
                f"| 其他操作 | 指令 / 方式 |\n"
                f"|---|---|\n"
                f"| **压缩当前上下文** | 输入 `/compact` |\n"
                f"| **清空直接新开** | 输入 `/new` |\n"
                f"| **继续当前对话** | 回复 `继续` 或直接重发（{confirm_min}m 内放行） |"
            )
        return (
            f"> [!NOTE]\n"
            f"> **🛡️ Context Guard · 已 0 Token 拦停**（空闲 `{idle_min}m / {ttl_min}m` · `~{tok_k}k tokens` · `{model_short}`）\n\n"
            f"| 操作 | 指令 / 方式 |\n"
            f"|---|---|\n"
            f"| **生成交接单** | 输入 `执行 handoff` |\n"
            f"| **压缩当前上下文** | 输入 `/compact` |\n"
            f"| **清空直接新开** | 输入 `/new` |\n"
            f"| **继续当前对话** | 回复 `继续` 或直接重发（{confirm_min}m 内放行） |"
        )
    handoff_lines = ""
    first_bullet = "  • 交接新开（推荐）：执行 handoff"
    if session_handoff and session_handoff.get("path"):
        hpath = str(session_handoff["path"])
        gen_at = str(session_handoff.get("generated_at") or "")
        gen_note = f"（{gen_at}）" if gen_at else ""
        resume_prompt = build_resume_prompt(hpath)
        handoff_lines = (
            f"\n本会话自动交接单已就绪{gen_note}：{hpath}\n"
            f"可复制接力提示词：{resume_prompt}\n"
        )
        first_bullet = "  • 交接新开（推荐 · 0 Token）：新开会话直接粘贴上方接力提示词"
    return (
        f"[Context Guard · 0 Token 拦停] 缓存可能已过期（空闲 {idle_min}m / 阈值 {ttl_min}m · ~{tok_k}k tok · {model_short}）"
        f"{handoff_lines}\n"
        f"请选择下一步：\n"
        f"{first_bullet}\n"
        f"  • 压缩上下文：/compact（须带斜杠）\n"
        f"  • 直接新开：/new 或 /clear\n"
        f"  • 继续沿用：{confirm_min} 分钟内回复「继续」或重发原消息"
    )


def build_mistake_message(agent: str, surface: str, raw_input: str) -> str:
    cleaned = raw_input.strip()
    if agent == "antigravity" and surface == "desktop":
        return (
            f"> [!WARNING]\n"
            f"> **🛡️ Context Guard · 防误触拦停（0 Token）**\n"
            f">\n"
            f"> 纯文字 `{cleaned}` 无法触发客户端命令，直发会全价重算上下文：\n"
            f"> 压缩请发 `/compact` · 新开请发 `/new` 或 `/clear` · 仍要继续请发 `继续`"
        )
    return (
        f"[Context Guard · 防误触拦停（0 Token）] 纯文字「{cleaned}」无法触发客户端命令：\n"
        f"  • 压缩：/compact  • 新开：/new 或 /clear  • 继续：回复「继续」"
    )


def compute_watermark(
    agent: str,
    payload: dict[str, Any],
    tx: dict[str, Any],
) -> str:
    file_size = int(tx.get("file_size") or 0)
    if agent == "codex":
        turn_id = str(payload.get("turn_id") or "").strip()
        if turn_id:
            return f"codex:turn={turn_id}:size={file_size}"
        return f"codex:size={file_size}"
    step_idx = int(tx.get("last_step_index") or 0)
    return f"{agent}:step={step_idx}:size={file_size}"


def _valid_idle_sec(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
        if MIN_AUTO_HANDOFF_IDLE_SEC <= val <= MAX_AUTO_HANDOFF_IDLE_SEC:
            return val
    except Exception:
        pass
    return None


def is_auto_handoff_disabled(policy: dict[str, Any] | None = None) -> bool:
    if os.environ.get("AUTO_HANDOFF_DISABLED") == "1":
        return True
    ah = (policy or {}).get("auto_handoff")
    if isinstance(ah, dict) and ah.get("enabled") is False:
        return True
    return False


def resolve_auto_handoff_idle_sec(
    agent: str,
    surface: str,
    policy: dict[str, Any] | None = None,
    mcfg: dict[str, Any] | None = None,
) -> int:
    # Priority: env override > policy.auto_handoff.idle_sec > family/user_overrides > fallback
    env_val = _valid_idle_sec(os.environ.get("AUTO_HANDOFF_IDLE_SEC", "").strip() or None)
    if env_val is not None:
        return env_val
    ah = (policy or {}).get("auto_handoff")
    if isinstance(ah, dict):
        global_val = _valid_idle_sec(ah.get("idle_sec"))
        if global_val is not None:
            return global_val
    fam_val = _valid_idle_sec((mcfg or {}).get("auto_handoff_idle_sec"))
    if fam_val is not None:
        return fam_val
    if agent == "antigravity" and surface == "desktop":
        return DESKTOP_AUTO_HANDOFF_IDLE_SEC
    return AUTO_HANDOFF_IDLE_SEC


def handle_turn_stop(
    agent: str,
    surface: str,
    session_id: str,
    session_key: str,
    payload: dict[str, Any],
    transcript_path: str | None,
    cwd: str | None,
    model_name: str | None,
    user_prompt: str,
    is_interrupt: bool = False,
) -> None:
    mode = os.environ.get("CONTEXT_GUARD_MODE", DEFAULT_CONTEXT_GUARD_MODE).strip().lower()
    if mode == "off":
        emit_stop_noop(agent)
        return

    auto_handoff_disabled = os.environ.get("AUTO_HANDOFF_DISABLED") == "1"
    now = time.time()
    maybe_prune_old_state(now)

    state_path = STATE_DIR / f"{session_key}.json"
    state, pre_status = load_state_with_status(state_path)
    if state is None:
        emit_stop_noop(agent)
        return

    is_human, reason = classify_session_origin(
        agent=agent,
        payload=payload,
        cwd=cwd,
        user_prompt=user_prompt,
        transcript_path=transcript_path,
        state=state,
    )
    if not is_human:
        if pre_status == "ok" and reason != "codex_meta:absent_unlatched":
            with session_state_lock(session_key) as locked:
                if locked:
                    latest, st_code = load_state_with_status(state_path)
                    if latest is not None and st_code == "ok":
                        latest["is_human_session"] = False
                        latest["non_human_reason"] = reason
                        latest["handoff_eligible"] = False
                        latest["handoff_due_ts"] = 0
                        save_json_file(state_path, latest)
        emit_stop_noop(agent)
        return

    # Codex stop_hook_active means a Stop hook forced continuation; wait for final idle stop.
    if agent == "codex" and bool(payload.get("stop_hook_active")):
        emit_stop_noop(agent)
        return

    term_reason = str(
        payload.get("terminationReason")
        or payload.get("termination_reason")
        or ("INTERRUPT" if is_interrupt else "")
    ).strip()

    # Auto-Handoff completion lock (Antigravity Desktop):
    # MUST run BEFORE the TERMINAL_CUSTOM_HOOK early return so that PostInvocation
    # termination (or normal NO_TOOL_CALL / ERROR / USER_CANCELED stop) ALWAYS locks
    # handoff_eligible=False and updates card_pushed_watermark -> zero loop & no re-block!
    if agent == "antigravity" and isinstance(state.get("auto_handoff_in_flight"), dict):
        raw_fully_idle = payload.get("fullyIdle")
        if raw_fully_idle is False:
            emit_stop_noop(agent)
            return
        tx = inspect_transcript(transcript_path)
        est_tokens = int(tx["tokens"])
        latest_cp_id = int(tx["checkpoint_id"])
        effective_model = (model_name or tx["model"] or state.get("last_model") or "").strip()
        watermark = compute_watermark(agent, payload, tx)
        with session_state_lock(session_key) as locked:
            if locked:
                latest, st_code = load_state_with_status(state_path)
                if latest is not None and st_code == "ok":
                    inflight = latest.pop("auto_handoff_in_flight", None)
                    latest.pop("pending_auto_handoff", None)
                    latest.pop("recent_auto_handoff", None)
                    latest.pop("pending_push_card", None)
                    if not isinstance(inflight, dict):
                        emit_stop_noop(agent)
                        return
                    latest["initialized"] = True
                    latest["is_human_session"] = True
                    latest["agent"] = agent
                    latest["session_id"] = session_id
                    latest["session_key"] = session_key
                    latest["status"] = "idle"
                    latest["fully_idle"] = True
                    latest["idle_since_ts"] = now
                    latest["last_seen_ts"] = now
                    cur_seq = latest.get("turn_seq")
                    if isinstance(cur_seq, int) and not isinstance(cur_seq, bool) and cur_seq > 0:
                        latest["last_completed_turn_seq"] = cur_seq
                    tx_step = int(tx.get("last_step_index") or 0)
                    tx_size = int(tx.get("file_size") or 0)
                    if tx_step > 0:
                        latest["last_completed_step_index"] = tx_step
                    if tx_size > 0:
                        latest["last_completed_tx_size"] = tx_size
                    if watermark:
                        latest["last_completed_watermark"] = watermark
                    latest["last_checkpoint_id"] = max(int(latest.get("last_checkpoint_id", 0)), latest_cp_id)
                    if est_tokens > 0:
                        latest["last_tokens"] = est_tokens
                    if effective_model:
                        latest["last_model"] = effective_model
                    if transcript_path:
                        latest["transcript_path"] = transcript_path
                    if cwd:
                        latest["cwd"] = cwd
                    if term_reason:
                        latest["last_stop_reason"] = term_reason
                    latest_u = (user_prompt or str(tx.get("last_user_prompt") or "")).strip()
                    if latest_u and not latest_u.startswith(PUSH_CARD_PROMPT_PREFIX):
                        latest["last_user_prompt"] = latest_u
                    latest["handoff_eligible"] = False
                    latest["handoff_due_ts"] = 0
                    if inflight.get("tool_completed") is True:
                        if watermark:
                            latest["card_pushed_watermark"] = watermark
                        latest["card_pushed_ts"] = now
                        if isinstance(latest.get("auto_handoff"), dict) and watermark:
                            latest["auto_handoff"]["post_turn_watermark"] = watermark
                    else:
                        if watermark:
                            latest["auto_handoff_failed_watermark"] = watermark
                    save_json_file(state_path, latest)
        emit_stop_noop(agent)
        return

    # Do not reset idle clock or activity version when Context Guard itself just blocked the turn.
    if agent == "antigravity" and term_reason == "TERMINAL_CUSTOM_HOOK":
        emit_stop_noop(agent)
        return

    trusted_identity = detect_trusted_orca_identity(agent, session_id, transcript_path)
    pre_turn_seq = int(state.get("turn_seq") or 0) if isinstance(state.get("turn_seq"), int) else 0

    if agent == "antigravity":
        raw_fully_idle = payload.get("fullyIdle")
        # Require explicit boolean fullyIdle; missing or wrong type is rejected conservatively.
        if not isinstance(raw_fully_idle, bool):
            emit_stop_noop(agent)
            return
        if raw_fully_idle is False:
            with session_state_lock(session_key) as locked:
                if locked:
                    latest, st_code = load_state_with_status(state_path)
                    if latest is not None and st_code == "ok":
                        if latest.get("is_human_session") is False:
                            emit_stop_noop(agent)
                            return
                        cur_seq = latest.get("turn_seq")
                        if (
                            latest.get("status") in ("running", "background_running")
                            and isinstance(cur_seq, int)
                            and not isinstance(cur_seq, bool)
                            and cur_seq > 0
                            and (pre_turn_seq <= 0 or cur_seq == pre_turn_seq)
                        ):
                            latest["initialized"] = True
                            latest["is_human_session"] = True
                            latest["agent"] = agent
                            latest["session_id"] = session_id
                            latest["session_key"] = session_key
                            latest["status"] = "background_running"
                            latest["fully_idle"] = False
                            latest["idle_since_ts"] = 0
                            latest["last_seen_ts"] = now
                            latest["handoff_eligible"] = False
                            latest["handoff_due_ts"] = 0
                            latest["last_stop_reason"] = term_reason
                            if transcript_path:
                                latest["transcript_path"] = transcript_path
                            if cwd:
                                latest["cwd"] = cwd
                            apply_trusted_orca_identity(latest, trusted_identity)
                            save_json_file(state_path, latest)
            emit_stop_noop(agent)
            return

    tx = inspect_transcript(transcript_path)
    est_tokens = int(tx["tokens"])
    latest_cp_id = int(tx["checkpoint_id"])
    effective_model = (model_name or tx["model"] or state.get("last_model") or "").strip()

    policy = load_policy()
    _, mcfg = resolve_model_policy(policy, effective_model)
    min_tokens = int(mcfg.get("min_tokens", 100000))
    auto_handoff_disabled = is_auto_handoff_disabled(policy)

    watermark = compute_watermark(agent, payload, tx)

    last_output = str(
        payload.get("finalModelOutput")
        or payload.get("last_assistant_message")
        or ""
    ).strip()
    if last_output:
        last_output = redact_secrets(last_output)[:1200]

    is_control_prompt = bool(user_prompt and BYPASS_PROMPT_RE.search(user_prompt))

    with session_state_lock(session_key) as locked:
        if not locked:
            emit_stop_noop(agent)
            return
        latest, st_code = load_state_with_status(state_path)
        if latest is None:
            emit_stop_noop(agent)
            return
        # Never overwrite a concurrently latched non-human session.
        if latest.get("is_human_session") is False:
            emit_stop_noop(agent)
            return

        cur_seq_raw = latest.get("turn_seq")
        latest_turn_seq = (
            cur_seq_raw if isinstance(cur_seq_raw, int) and not isinstance(cur_seq_raw, bool) else 0
        )
        cur_status = str(latest.get("status") or "")

        if agent == "antigravity":
            # Reject late, duplicate, or unbound Stop events:
            # Must match an active running/background_running turn with verified transcript progression.
            if st_code != "ok" or cur_status not in ("running", "background_running"):
                emit_stop_noop(agent)
                return
            if latest_turn_seq <= 0 or (pre_turn_seq > 0 and latest_turn_seq != pre_turn_seq):
                emit_stop_noop(agent)
                return
            start_steps = latest.get("active_turn_initial_steps")
            tx_size = int(tx.get("file_size") or 0)
            tx_step = int(tx.get("last_step_index") or 0)
            tx_planner_step = int(tx.get("last_planner_step_index") if tx.get("last_planner_step_index") is not None else -1)
            prev_comp_step = int(latest.get("last_completed_step_index") or 0)
            prev_comp_size = int(latest.get("last_completed_tx_size") or 0)
            if (
                not isinstance(start_steps, int)
                or isinstance(start_steps, bool)
                or start_steps < 0
                or tx_size <= 0
                or tx_step <= 0
                or tx_planner_step < start_steps
                or tx_step < prev_comp_step
                or tx_size < prev_comp_size
            ):
                emit_stop_noop(agent)
                return
            turn_seq = latest_turn_seq
        else:
            # Guard against a blocked UserPromptSubmit unexpectedly firing Stop and resetting idle clock.
            pending_ts = float(latest.get("pending_confirm_ts") or 0.0)
            if cur_status != "running" and pending_ts > 0 and (now - pending_ts) < 10.0:
                emit_stop_noop(agent)
                return
            if cur_status == "running" and pre_turn_seq > 0 and latest_turn_seq > pre_turn_seq:
                emit_stop_noop(agent)
                return
            if cur_status == "idle" and pre_turn_seq > 0 and latest_turn_seq > pre_turn_seq:
                emit_stop_noop(agent)
                return
            turn_seq = latest_turn_seq if latest_turn_seq > 0 else (pre_turn_seq if pre_turn_seq > 0 else 1)

        existing_auto = latest.get("auto_handoff") if isinstance(latest.get("auto_handoff"), dict) else {}
        last_handoff_wm = str(existing_auto.get("watermark") or "")
        post_handoff_wm = str(existing_auto.get("post_turn_watermark") or "")
        card_pushed_wm = str(latest.get("card_pushed_watermark") or "")
        manual_handoff_wm = str(latest.get("manual_handoff_watermark") or "")
        handoff_eligible = (
            not auto_handoff_disabled
            and not is_control_prompt
            and est_tokens >= min_tokens
            and bool(watermark)
            and int(tx.get("file_size") or 0) > 0
            and watermark != last_handoff_wm
            and watermark != post_handoff_wm
            and watermark != card_pushed_wm
            and watermark != manual_handoff_wm
        )

        latest["initialized"] = True
        latest["is_human_session"] = True
        latest["agent"] = agent
        latest["session_id"] = session_id
        latest["session_key"] = session_key
        latest["status"] = "idle"
        latest["fully_idle"] = True
        latest["idle_since_ts"] = now
        latest["last_seen_ts"] = now
        latest["turn_seq"] = turn_seq
        latest["last_completed_turn_seq"] = turn_seq
        latest["last_completed_step_index"] = int(tx.get("last_step_index") or 0)
        latest["last_completed_watermark"] = watermark
        latest["last_completed_tx_size"] = int(tx.get("file_size") or 0)
        latest["last_checkpoint_id"] = max(int(latest.get("last_checkpoint_id", 0)), latest_cp_id)
        latest["last_tokens"] = est_tokens
        if effective_model:
            latest["last_model"] = effective_model
        if transcript_path:
            latest["transcript_path"] = transcript_path
        if cwd:
            latest["cwd"] = cwd
        if term_reason:
            latest["last_stop_reason"] = term_reason
        if last_output:
            latest["last_output_excerpt"] = last_output
        # Sync last_user_prompt on Stop so mid-turn queued user messages (which skip PreInvocation)
        # do not cause the next <SYSTEM_MESSAGE> auto-handoff wakeup to look like a new human turn.
        latest_u = (user_prompt or str(tx.get("last_user_prompt") or "")).strip()
        if latest_u and not latest_u.startswith(PUSH_CARD_PROMPT_PREFIX):
            latest["last_user_prompt"] = latest_u
        latest.pop("recent_auto_handoff", None)
        handoff_idle_sec = resolve_auto_handoff_idle_sec(agent, surface, policy, mcfg)
        latest["handoff_idle_sec"] = handoff_idle_sec
        latest["handoff_eligible"] = handoff_eligible
        latest["handoff_due_ts"] = (now + handoff_idle_sec) if handoff_eligible else 0
        if is_control_prompt and user_prompt and re.search(r"(?:handoff|交接)", user_prompt, re.IGNORECASE):
            latest["manual_handoff_watermark"] = watermark
        apply_trusted_orca_identity(latest, trusted_identity)
        save_json_file(state_path, latest)
    emit_stop_noop(agent)


def detect_auto_handoff_trigger(
    transcript_path: str | None,
    auto_token: str,
    last_completed_step: int,
    user_prompt: str,
    prev_user_prompt: str,
) -> str:
    """Detect whether the current PreInvocation turn is our Auto-Handoff wakeup.

    Returns:
      - "legacy_as_user": synthetic user message starting with PUSH_CARD_PROMPT_PREFIX
        (needs PreInvocation injectSteps with [AUTO_HANDOFF_TASK]).
      - "system_wakeup": `agentapi send-message` (without --as-user) <SYSTEM_MESSAGE>
        wakeup that already carries [AUTO_HANDOFF_TASK] and preserves Desktop UI cache
        bucket & model (latch auto_handoff_in_flight, no injectSteps needed).
      - "none": normal human turn (preempted or unrelated).
    """
    prompt_trimmed = (user_prompt or "").strip()
    if prompt_trimmed.startswith(PUSH_CARD_PROMPT_PREFIX):
        return "legacy_as_user"

    if transcript_path:
        try:
            p = Path(transcript_path).expanduser()
            st = p.stat()
            if st.st_size > 0:
                tail_bytes = min(st.st_size, 16384)
                with p.open("rb") as f:
                    if st.st_size > tail_bytes:
                        f.seek(st.st_size - tail_bytes)
                    chunk = f.read(tail_bytes).decode("utf-8", errors="ignore")
                recent_objs: list[dict[str, Any]] = []
                for line in reversed(chunk.splitlines()):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(obj, dict):
                        recent_objs.append(obj)
                        if len(recent_objs) >= 3:
                            break
                for obj in recent_objs:
                    step_idx = int(obj.get("step_index") or 0)
                    if last_completed_step > 0 and step_idx <= last_completed_step:
                        break
                    otype = str(obj.get("type") or "")
                    content = str(obj.get("content") or "")
                    if otype == "SYSTEM_MESSAGE" and (
                        (auto_token and auto_token in content)
                        or "[AUTO_HANDOFF_TASK]" in content
                    ):
                        return "system_wakeup"
                    if otype == "USER_INPUT":
                        return "none"
        except Exception:
            pass

    # Fallback if the SYSTEM_MESSAGE step has not been flushed to transcript_full.jsonl yet:
    # on a system wakeup, lastUserInput stays identical to the prior turn's last_user_prompt.
    if prev_user_prompt and prompt_trimmed == prev_user_prompt.strip():
        return "system_wakeup"
    if not prev_user_prompt and not prompt_trimmed:
        return "system_wakeup"
    return "none"


def build_auto_handoff_system_instruction(conv_id: str, token: str) -> str:
    return (
        "[AUTO_HANDOFF_TASK] 请利用当前热缓存上下文，直接总结一份高质量会话交接单"
        "（严格遵循 ~/.agents/skills/handoff/SKILL.md 的 5 段式结构，≤80 行，只写高信号已确认事实，严禁编造或泄漏敏感凭据）：\n"
        "- 标题行：`# Handoff: <一句话任务标题>`，附时间、工作目录、目标与完成标准\n"
        "- `## 1. 不可违反的负向约束（原样保留）`（含本轮明确不做/Exclusions 的范围边界）\n"
        "- `## 2. 真实磁盘现场`（仓库/分支、已确认改动文件与关键行号、产出路径；若存在多目录/多端/衍生模板，显式标注多产物同步状态；被剪枝的重要历史文档可附 1 行冷档案路径索引）\n"
        "- `## 3. 已确认事实与关键决策（带一手依据）`（重点保留历史关键决策、核心结论与用户拍板口径，用「结论 → 原因/已否决方案」写清源码里读不出来的业务规则、体验阈值与品味偏好；若上文已有前序交接单或压缩摘要，优先原样继承未过期决策与约束，防二次衰减）\n"
        "- `## 4. 已证伪路径与未闭环项（防重踩 / 防误判）`（分开列出失败路径与当前未解报错/未验证项/待确认问题）\n"
        "- `## 5. 下一步第一条具体指令`（1–3 条）\n\n"
        "硬性约束：\n"
        "1. **不要调用任何其他工具**（禁止读文件、跑命令、搜代码），仅基于当前对话记忆总结；\n"
        "2. **立即单次调用** `publish_handoff_card`（MCP server: `context-handoff_handoff`），参数："
        f'`title`、`markdown`、`slug`（可选）、`conversation_id: "{conv_id}"`、`request_token: "{token}"`；\n'
        "3. 若工具调用后仍需回复，仅回复「已生成交接卡」（≤10 字，严禁复述交接单内容）。"
    )


def handle_turn_start(
    agent: str,
    surface: str,
    session_id: str,
    session_key: str,
    payload: dict[str, Any],
    transcript_path: str | None,
    cwd: str | None,
    invocation_num: int | None,
    model_name: str | None,
    user_prompt: str,
) -> None:
    # Antigravity PreInvocation fires before every model call in a turn; gate to turn start only.
    if agent == "antigravity" and invocation_num is not None and invocation_num != 0:
        emit_json({})
        return

    mode = os.environ.get("CONTEXT_GUARD_MODE", DEFAULT_CONTEXT_GUARD_MODE).strip().lower()
    if mode == "off":
        emit_json({})
        return

    now = time.time()
    maybe_prune_old_state(now)

    state_path = STATE_DIR / f"{session_key}.json"
    state, pre_status = load_state_with_status(state_path)
    if state is None:
        # Fail-open for Context Guard UX; never overwrite unreadable/corrupted state.
        emit_json({})
        return

    is_human, non_human_reason = classify_session_origin(
        agent=agent,
        payload=payload,
        cwd=cwd,
        user_prompt=user_prompt,
        transcript_path=transcript_path,
        state=state,
    )
    if not is_human:
        if non_human_reason != "codex_meta:absent_unlatched" and state.get("is_human_session") is not False:
            with session_state_lock(session_key) as locked:
                if locked:
                    latest, st_code = load_state_with_status(state_path)
                    if latest is not None:
                        latest["is_human_session"] = False
                        latest["non_human_reason"] = non_human_reason
                        latest["handoff_eligible"] = False
                        latest["handoff_due_ts"] = 0
                        save_json_file(state_path, latest)
        emit_json({})
        return

    trusted_identity = detect_trusted_orca_identity(agent, session_id, transcript_path)
    raw_init_steps = payload.get("initialNumSteps")
    initial_num_steps = (
        raw_init_steps
        if isinstance(raw_init_steps, int) and not isinstance(raw_init_steps, bool) and raw_init_steps >= 0
        else None
    )

    tx = inspect_transcript(transcript_path)
    est_tokens = int(tx["tokens"])
    latest_cp_id = int(tx["checkpoint_id"])
    effective_model = (model_name or tx["model"] or state.get("last_model") or "").strip()

    policy = load_policy()
    _, mcfg = resolve_model_policy(policy, effective_model)
    block_idle_sec = int(mcfg.get("effective_block_idle_sec", 900))
    min_tokens = int(mcfg.get("min_tokens", 100000))
    confirm_window_sec = int(policy.get("confirm_window_sec", DEFAULT_CONFIRM_WINDOW_SEC))
    cooldown_sec = int(policy.get("cooldown_sec", DEFAULT_COOLDOWN_SEC))

    prev_seen = max(float(state.get("idle_since_ts") or 0), float(state.get("last_seen_ts") or 0))
    prev_allow = float(state.get("last_allow_ts", 0))
    pending_confirm_ts = float(state.get("pending_confirm_ts", 0))
    prev_cp = int(state.get("last_checkpoint_id", 0))
    initialized = bool(state.get("initialized", False))

    # Cold-start fallback: if this is the first time the hook sees an existing old session,
    # fall back to the transcript's previous activity timestamp instead of treating idle as 0.
    effective_last_ts = prev_seen if prev_seen > 0 else float(tx["prev_activity_ts"] or 0.0)
    idle_sec = (now - effective_last_ts) if effective_last_ts > 0 else 0.0

    # Proactive 4m30s (270s) LLM hot-cache Auto-Handoff turn (Antigravity Desktop):
    # When our sidecar wakes the conversation via `agentapi send-message` (without --as-user,
    # preserving Desktop UI Bucket A cache & exact model), allow it through and latch
    # `auto_handoff_in_flight` so that:
    #   1) `publish_handoff_card` writes the 5-section handoff & renders the inline MCP App card;
    #   2) `PostInvocation` terminates after the tool call to keep it strictly 1 LLM call;
    #   3) `Stop` clears `auto_handoff_in_flight`, locks `handoff_eligible=False`, and updates
    #      `card_pushed_watermark = last_completed_watermark`.
    pending_auto = state.get("pending_auto_handoff")
    if (
        agent == "antigravity"
        and surface == "desktop"
        and isinstance(pending_auto, dict)
        and pending_auto.get("token")
    ):
        auto_created = float(pending_auto.get("created_ts") or 0.0)
        auto_fresh = auto_created > 0 and (now - auto_created) <= 60.0
        auto_token = str(pending_auto.get("token"))
        trigger_kind = (
            detect_auto_handoff_trigger(
                transcript_path=transcript_path,
                auto_token=auto_token,
                last_completed_step=int(state.get("last_completed_step_index") or 0),
                user_prompt=user_prompt,
                prev_user_prompt=str(state.get("last_user_prompt") or ""),
            )
            if auto_fresh
            else "none"
        )
        if trigger_kind in ("system_wakeup", "legacy_as_user"):
            source_wm = str(pending_auto.get("watermark") or state.get("last_completed_watermark") or "")
            auto_idle_sec = int(
                pending_auto.get("idle_sec")
                or state.get("handoff_idle_sec")
                or DESKTOP_AUTO_HANDOFF_IDLE_SEC
            )
            with session_state_lock(session_key) as locked:
                if locked:
                    latest, _ = load_state_with_status(state_path)
                    if latest is not None and latest.get("is_human_session") is not False:
                        latest.pop("pending_auto_handoff", None)
                        latest.pop("pending_push_card", None)
                        latest["initialized"] = True
                        latest["is_human_session"] = True
                        latest["agent"] = agent
                        latest["session_id"] = session_id
                        latest["session_key"] = session_key
                        latest["status"] = "running"
                        latest["fully_idle"] = False
                        latest["turn_seq"] = max(int(latest.get("turn_seq") or 0), int(state.get("turn_seq") or 0)) + 1
                        latest["active_since_ts"] = now
                        latest["active_turn_initial_steps"] = initial_num_steps
                        latest["active_turn_start_tx_size"] = int(tx.get("file_size") or 0)
                        latest["handoff_eligible"] = False
                        latest["handoff_due_ts"] = 0
                        latest["input_epoch"] = int(latest.get("input_epoch") or 0) + 1
                        latest["idle_since_ts"] = 0
                        latest["last_seen_ts"] = now
                        latest["pending_confirm_ts"] = 0
                        latest["blocked_prompt"] = ""
                        latest["auto_handoff_in_flight"] = {
                            "token": auto_token,
                            "source_watermark": source_wm,
                            "idle_sec": auto_idle_sec,
                            "started_ts": now,
                            "tool_completed": False,
                            "handoff_path": "",
                        }
                        if effective_model:
                            latest["last_model"] = effective_model
                        if transcript_path:
                            latest["transcript_path"] = transcript_path
                        if cwd:
                            latest["cwd"] = cwd
                        apply_trusted_orca_identity(latest, trusted_identity)
                        save_json_file(state_path, latest)
            if trigger_kind == "legacy_as_user":
                emit_json(
                    {
                        "injectSteps": [
                            {
                                "systemMessage": {
                                    "systemMessage": build_auto_handoff_system_instruction(
                                        session_id, auto_token
                                    ),
                                }
                            }
                        ]
                    }
                )
            else:
                emit_json({})
            return

    # Antigravity CHECKPOINT detection (post-compaction recovery seatbelt)
    just_compacted = agent == "antigravity" and initialized and latest_cp_id > prev_cp

    # User explicitly requested compact/new/clear/handoff -> never block
    is_control_prompt = bool(user_prompt and BYPASS_PROMPT_RE.search(user_prompt))

    # User resent within confirm window after seeing the block prompt -> check foolproof guards first
    in_confirm_window = (
        mode == "block" and pending_confirm_ts > 0 and (now - pending_confirm_ts) <= confirm_window_sec
    )
    is_plain_slash_mistake = bool(user_prompt and PLAIN_SLASH_CMD_RE.match(user_prompt))

    if in_confirm_window and is_plain_slash_mistake:
        # Prevent burning a full cold-cache turn on plain text "压缩"/"新建",
        # while invalidating any pending auto-handoff timer for this session.
        with session_state_lock(session_key) as locked:
            if locked:
                latest, st_code = load_state_with_status(state_path)
                if latest is not None and latest.get("is_human_session") is not False:
                    latest["pending_confirm_ts"] = now
                    latest["handoff_eligible"] = False
                    latest["handoff_due_ts"] = 0
                    latest["input_epoch"] = int(latest.get("input_epoch") or 0) + 1
                    save_json_file(state_path, latest)
        emit_block(agent, surface, build_mistake_message(agent, surface, user_prompt))
        return

    # If the auto-handoff card was already proactively displayed in this Antigravity Desktop
    # conversation for the current idle version, the user has already seen it -> do NOT block!
    current_wm = str(state.get("last_completed_watermark") or "").strip()
    card_already_shown = (
        agent == "antigravity"
        and surface == "desktop"
        and bool(current_wm)
        and str(state.get("card_pushed_watermark") or "").strip() == current_wm
    )

    should_gate = (
        not just_compacted
        and not is_control_prompt
        and not in_confirm_window
        and not card_already_shown
        and idle_sec >= block_idle_sec
        and est_tokens >= min_tokens
        and (now - prev_allow) >= cooldown_sec
    )

    session_handoff = resolve_session_handoff(state, session_key, cwd)

    if should_gate and mode == "block":
        # Preserve effective_last_ts and last_completed_watermark for resume prompt lookup,
        # while immediately invalidating any pending auto-handoff timer via handoff_eligible=False & input_epoch++.
        with session_state_lock(session_key) as locked:
            if locked:
                latest, st_code = load_state_with_status(state_path)
                if latest is not None and latest.get("is_human_session") is not False:
                    latest["initialized"] = True
                    latest["is_human_session"] = True
                    latest["agent"] = agent
                    latest["session_id"] = session_id
                    latest["session_key"] = session_key
                    latest["last_seen_ts"] = effective_last_ts if effective_last_ts > 0 else now
                    if not float(latest.get("idle_since_ts") or 0) and effective_last_ts > 0:
                        latest["idle_since_ts"] = effective_last_ts
                        latest["status"] = "idle"
                    latest["last_checkpoint_id"] = max(int(latest.get("last_checkpoint_id", 0)), prev_cp, latest_cp_id)
                    latest["last_model"] = effective_model
                    if transcript_path:
                        latest["transcript_path"] = transcript_path
                    if cwd:
                        latest["cwd"] = cwd
                    latest["pending_confirm_ts"] = now
                    latest["handoff_eligible"] = False
                    latest["handoff_due_ts"] = 0
                    latest["input_epoch"] = int(latest.get("input_epoch") or 0) + 1
                    if user_prompt.strip():
                        latest["blocked_prompt"] = redact_secrets(user_prompt.strip())[:4000]
                    apply_trusted_orca_identity(latest, trusted_identity)
                    save_json_file(state_path, latest)
                    session_handoff = resolve_session_handoff(latest, session_key, cwd) or session_handoff

        # Desktop handoffs are generated exclusively by the LLM hot-cache MCP App flow
        # (never invoke the regex auto-handoff.py script on Antigravity Desktop).

        msg = build_block_message(
            agent=agent,
            surface=surface,
            model_display=str(mcfg.get("display_name") or effective_model or "当前模型"),
            model_raw=effective_model,
            idle_min=max(1, int(idle_sec // 60)),
            tok_k=max(1, int(round(est_tokens / 1000.0))),
            ttl_min=max(1, int(round(block_idle_sec / 60.0))),
            strategy_note=str(mcfg.get("strategy_note") or ""),
            confirm_sec=confirm_window_sec,
            session_handoff=session_handoff,
        )
        emit_block(agent, surface, msg)
        return

    # Proceeding with this turn: capture any stashed prompt before clearing
    stashed_prompt = str(state.get("blocked_prompt") or "").strip() if in_confirm_window else ""
    is_short_continue = bool(in_confirm_window and user_prompt and SHORT_CONTINUE_RE.match(user_prompt))

    with session_state_lock(session_key) as locked:
        if locked:
            latest, st_code = load_state_with_status(state_path)
            if latest is not None and latest.get("is_human_session") is not False:
                latest["initialized"] = True
                latest["is_human_session"] = True
                latest["agent"] = agent
                latest["session_id"] = session_id
                latest["session_key"] = session_key
                latest["status"] = "running"
                latest["fully_idle"] = False
                latest["turn_seq"] = max(int(latest.get("turn_seq") or 0), int(state.get("turn_seq") or 0)) + 1
                latest["active_since_ts"] = now
                latest["active_turn_initial_steps"] = initial_num_steps
                latest["active_turn_start_tx_size"] = int(tx.get("file_size") or 0)
                latest["handoff_eligible"] = False
                latest["handoff_due_ts"] = 0
                latest["input_epoch"] = int(latest.get("input_epoch") or 0) + 1
                latest["idle_since_ts"] = 0
                latest["last_seen_ts"] = now
                latest["last_checkpoint_id"] = max(int(latest.get("last_checkpoint_id", 0)), prev_cp, latest_cp_id)
                if effective_model:
                    latest["last_model"] = effective_model
                if transcript_path:
                    latest["transcript_path"] = transcript_path
                if cwd:
                    latest["cwd"] = cwd
                if not latest.get("first_user_prompt") and user_prompt.strip():
                    latest["first_user_prompt"] = redact_secrets(user_prompt.strip())[:600]
                if user_prompt:
                    latest["last_user_prompt"] = user_prompt
                latest.pop("pending_push_card", None)
                popped_pending = latest.pop("pending_auto_handoff", None)
                if (
                    isinstance(popped_pending, dict)
                    and popped_pending.get("token")
                    and (now - float(popped_pending.get("created_ts") or 0.0)) <= 120.0
                ):
                    latest["recent_auto_handoff"] = popped_pending
                else:
                    latest.pop("recent_auto_handoff", None)
                latest.pop("auto_handoff_in_flight", None)
                latest["pending_confirm_ts"] = 0
                latest["blocked_prompt"] = ""
                if in_confirm_window or (should_gate and mode == "warn"):
                    latest["last_allow_ts"] = now
                apply_trusted_orca_identity(latest, trusted_identity)
                save_json_file(state_path, latest)

    if is_short_continue and stashed_prompt and agent != "antigravity":
        # Codex / Claude / TRAE discard the blocked prompt from history; re-inject it automatically
        emit_prompt_context(
            f"[Context Guard · 已确认继续] 用户确认沿用当前上下文，请直接执行上一条被拦截的原请求：\n{stashed_prompt}",
        )
        return

    if just_compacted:
        snap = collect_workspace_snapshot(cwd, session_handoff=session_handoff)
        recovery = (
            "[Context Guard · 压缩后现场恢复]\n"
            "检测到本会话刚刚完成上下文压缩（CHECKPOINT）。继续执行前请复核用户的负向约束与以下真实磁盘现场：\n"
            f"{snap}"
        )
        emit_post_compact(agent, recovery)
        return

    if should_gate and mode == "warn":
        extra = ""
        if session_handoff and session_handoff.get("path"):
            extra = f" 本会话交接单已就绪：`{session_handoff['path']}`。"
        emit_warning(
            agent,
            surface,
            f"[Context Guard] 已空闲约 {int(idle_sec // 60)} 分钟，"
            f"上下文约 {max(1, int(round(est_tokens / 1000.0)))}k tokens，缓存可能已过期。"
            f"本轮未拦停，无需重发；后续可考虑 /compact 或 handoff 后新开会话。{extra}",
        )
        return

    emit_json({})


def handle_post_invocation(
    agent: str,
    surface: str,
    session_key: str,
) -> None:
    if agent != "antigravity" or surface != "desktop":
        emit_json({})
        return
    if not AUTO_HANDOFF_POST_TERMINATE:
        emit_json({})
        return
    state_path = STATE_DIR / f"{session_key}.json"
    state, st_code = load_state_with_status(state_path)
    if state is None or st_code != "ok":
        emit_json({})
        return
    inflight = state.get("auto_handoff_in_flight")
    if not isinstance(inflight, dict) or inflight.get("tool_completed") is not True:
        emit_json({})
        return
    if inflight.get("terminate_emitted") is True:
        emit_json({})
        return
    with session_state_lock(session_key) as locked:
        if locked:
            latest, cur_code = load_state_with_status(state_path)
            if latest is not None and cur_code == "ok":
                cur_inf = latest.get("auto_handoff_in_flight")
                if isinstance(cur_inf, dict) and cur_inf.get("tool_completed") is True:
                    cur_inf["terminate_emitted"] = True
                    latest["auto_handoff_in_flight"] = cur_inf
                    save_json_file(state_path, latest)
    emit_json({"terminationBehavior": "terminate"})


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--agent", choices=["codex", "antigravity", "claude", "trae"], required=True)
    parser.add_argument(
        "--event",
        choices=["user_prompt", "pre_invocation", "post_invocation", "pre_compact", "post_compact", "stop", "interrupt"],
        required=True,
    )
    try:
        args = parser.parse_args()
    except SystemExit:
        return 0

    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        if args.event == "stop":
            emit_stop_noop(args.agent)
        else:
            emit_json({})
        return 0

    session_id = (
        payload.get("session_id")
        or payload.get("conversationId")
        or payload.get("conversation_id")
        or payload.get("thread_id")
        or ""
    )
    transcript_path = payload.get("transcript_path") or payload.get("transcriptPath")
    workspace_paths = payload.get("workspacePaths")
    cwd = payload.get("cwd") or (
        workspace_paths[0] if isinstance(workspace_paths, list) and workspace_paths else None
    )
    inv_num = payload.get("invocationNum")
    if isinstance(inv_num, bool):
        inv_num = None

    model_name = (
        payload.get("modelName")
        or payload.get("model_name")
        or payload.get("lastResponseModel")
        or payload.get("last_response_model")
        or payload.get("model")
        or ""
    )
    user_prompt = str(
        payload.get("prompt")
        or payload.get("lastUserInput")
        or payload.get("last_user_input")
        or ""
    )

    if not session_id:
        session_id = str(transcript_path or cwd or "default")

    session_key = f"{args.agent}__{safe_session_key(str(session_id))}"

    if args.event == "pre_compact":
        handle_pre_compact(session_key, str(cwd) if cwd else None)
    elif args.event == "post_compact":
        handle_post_compact(args.agent, session_key, str(cwd) if cwd else None)
    elif args.event == "post_invocation":
        handle_post_invocation(
            agent=args.agent,
            surface=detect_surface(args.agent, payload),
            session_key=session_key,
        )
    elif args.event in ("stop", "interrupt"):
        handle_turn_stop(
            agent=args.agent,
            surface=detect_surface(args.agent, payload),
            session_id=str(session_id),
            session_key=session_key,
            payload=payload,
            transcript_path=str(transcript_path) if transcript_path else None,
            cwd=str(cwd) if cwd else None,
            model_name=str(model_name) if model_name else None,
            user_prompt=user_prompt,
            is_interrupt=(args.event == "interrupt"),
        )
    else:
        handle_turn_start(
            agent=args.agent,
            surface=detect_surface(args.agent, payload),
            session_id=str(session_id),
            session_key=session_key,
            payload=payload,
            transcript_path=str(transcript_path) if transcript_path else None,
            cwd=str(cwd) if cwd else None,
            invocation_num=inv_num if isinstance(inv_num, int) else None,
            model_name=str(model_name) if model_name else None,
            user_prompt=user_prompt,
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        # Strictly fail-open
        try:
            if "--agent" in sys.argv and "antigravity" in sys.argv and "stop" in sys.argv:
                sys.stdout.write('{"decision":""}')
            else:
                sys.stdout.write("{}")
            sys.stdout.flush()
        except Exception:
            pass
        raise SystemExit(0)
