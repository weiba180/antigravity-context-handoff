#!/usr/bin/env python3
"""On-demand, single-shot, same-session incremental handoff writer.

Design guarantees:
  - Zero daemon, zero polling, zero launchd/cron: meant to be triggered by a
    host-provided cancellable idle event (once available) or explicit one-shot CLI.
  - Strict parity with Context Guard: only processes human interactive sessions
    whose context size meets the same per-model-family `min_tokens` policy.
  - Zero cold-read / zero session wakeup / zero full-transcript LLM upload:
    reads only bounded incremental delta from `cursor_byte_offset` (or bounded
    high-signal post-checkpoint excerpt on first write) + read-only `git status`,
    rendering a concise <=80-line handoff Markdown with strict session binding.
  - Idempotent per activity version (`watermark`) and race-safe via per-session
    `fcntl.flock` + pre-commit `turn_seq` / `transcript_size` re-verification.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import signal
import sqlite3
import stat as stat_mod
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HOOK_DIR = Path.home() / ".agents" / "hooks"
STATE_DIR = HOOK_DIR / ".state"
POLICY_PATH = HOOK_DIR / "cache_ttl_policy.json"
HANDOFF_DIR = Path.home() / ".agents" / "handoffs"
BOTS_ROOT = Path.home() / ".orca" / "bots"
ORCA_AGY_SESSIONS_ROOT = Path.home() / "Library" / "Application Support" / "orca" / "agy-sessions"
TZ = timezone(timedelta(hours=8))

DEFAULT_IDLE_SEC = 300
MAX_DELTA_BYTES = 131072
MAX_EXCERPT_CHARS = 16000
MAX_STATE_FILE_BYTES = 262144
LOCK_TIMEOUT_SEC = 3.0

SESSION_KEY_RE = re.compile(r"^(antigravity|codex|claude|trae)__([A-Za-z0-9][A-Za-z0-9._-]{0,127})$")
ORCA_SESSION_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
AGY_APP_HASH_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)
META_BLOCK_RE = re.compile(r"<!--\s*auto-handoff-meta\s*\n(.*?)\n-->", re.DOTALL)

_SIGTERM_RECEIVED = False


def _handle_sigterm(_signum: int, _frame: Any) -> None:
    global _SIGTERM_RECEIVED
    _SIGTERM_RECEIVED = True

SECRET_REDACT_RE = re.compile(
    r"(?i)(\b(?:bearer|token|api[_-]?key|csrf[_-]?token|secret|password|authorization)\b\s*[:=]\s*['\"]?)"
    r"([^\s'\",;]{6,})"
    r"|\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{16,}|AKIA[0-9A-Z]{16})\b"
)
CONSTRAINT_RE = re.compile(
    r"(?:禁止|不要|不得|严禁|不改|不跑|不能|切勿|只读|保留现场|不提交|不要结单|never\b|do not\b|must not\b)",
    re.IGNORECASE,
)


def redact_secrets(text: str) -> str:
    if not text:
        return ""

    def _repl(m: re.Match[str]) -> str:
        if m.group(1):
            return f"{m.group(1)}<REDACTED>"
        return "<REDACTED>"

    return SECRET_REDACT_RE.sub(_repl, text)


def safe_session_key(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw.strip())
    if len(cleaned) <= 64 and cleaned:
        return cleaned
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:32]


def load_json(path: Path) -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def load_json_strict(path: Path, max_bytes: int = MAX_STATE_FILE_BYTES) -> tuple[dict[str, Any] | None, str]:
    fd: int | None = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(path), flags)
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            return None, "state_not_regular_file"
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None, "state_unexpected_owner"
        if (st.st_mode & 0o022) != 0:
            return None, "state_group_or_world_writable"
        if st.st_size <= 0:
            return None, "state_empty"
        if st.st_size > max_bytes:
            return None, "state_too_large"
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = os.read(fd, 16384)
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                return None, "state_grew_past_limit"
            chunks.append(buf)
        parsed = json.loads(b"".join(chunks).decode("utf-8"))
        if not isinstance(parsed, dict):
            return None, "state_not_object"
        return parsed, "ok"
    except FileNotFoundError:
        return None, "state_not_found"
    except Exception as exc:
        return None, f"state_read_error:{type(exc).__name__}"
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass


def _write_bytes_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise OSError("parent_dir_is_symlink")
    if path.is_symlink():
        raise OSError("target_is_symlink")
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{secrets.token_hex(4)}")
    fd: int | None = None
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp), flags, 0o600)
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


def save_json_atomic(path: Path, data: dict[str, Any]) -> None:
    _write_bytes_atomic(path, json.dumps(data, ensure_ascii=False).encode("utf-8"))


def write_text_atomic(path: Path, content: str) -> None:
    _write_bytes_atomic(path, content.encode("utf-8"))


def resolve_strict_no_symlink(raw_path: str, expected_kind: str) -> tuple[Path | None, str]:
    if not isinstance(raw_path, str) or not raw_path or "\0" in raw_path:
        return None, "invalid_path"
    if not os.path.isabs(raw_path):
        return None, "non_absolute_path"
    if ".." in Path(raw_path).parts:
        return None, "path_traversal"
    norm = os.path.normpath(raw_path)
    p = Path(norm)
    try:
        cur = Path(p.anchor)
        if cur.is_symlink():
            return None, "symlink_in_path"
        for part in p.parts[1:]:
            cur = cur / part
            if cur.is_symlink():
                return None, "symlink_in_path"
        real = p.resolve(strict=True)
        if str(real) != norm:
            return None, "realpath_mismatch"
        if expected_kind == "dir" and not real.is_dir():
            return None, "not_a_directory"
        if expected_kind == "file" and not real.is_file():
            return None, "not_a_regular_file"
        return real, "ok"
    except FileNotFoundError:
        return None, "enoent"
    except Exception as exc:
        return None, f"resolve_error:{type(exc).__name__}"


def fstat_regular_no_symlink(path: Path) -> tuple[os.stat_result | None, str]:
    fd: int | None = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(path), flags)
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            return None, "not_regular_file"
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None, "unexpected_owner"
        if st.st_size <= 0:
            return None, "empty_transcript"
        return st, "ok"
    except Exception as exc:
        return None, f"fstat_error:{type(exc).__name__}"
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass


def session_handoff_path(agent: str, session_key: str) -> Path:
    short_hash = hashlib.sha256(session_key.encode("utf-8", "ignore")).hexdigest()[:12]
    safe_agent = re.sub(r"[^a-z0-9_-]+", "", agent.lower()) or "agent"
    return HANDOFF_DIR / f"auto-{safe_agent}-{short_hash}.md"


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


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except Exception:
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except Exception:
        return default


def parse_existing_handoff_meta(path: Path) -> tuple[dict[str, str] | None, str]:
    fd: int | None = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(path), flags)
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            return None, "handoff_not_regular_file"
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None, "handoff_unexpected_owner"
        head = os.read(fd, 2048).decode("utf-8", errors="ignore")
        m = META_BLOCK_RE.search(head)
        if not m:
            return {}, "ok"
        meta: dict[str, str] = {}
        for line in m.group(1).splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
        return meta, "ok"
    except FileNotFoundError:
        return {}, "missing"
    except Exception as exc:
        return None, f"handoff_read_error:{type(exc).__name__}"
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass


def acquire_verified_flock(lock_path: Path, timeout_sec: float = LOCK_TIMEOUT_SEC) -> tuple[int | None, str]:
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    deadline = time.monotonic() + max(0.1, timeout_sec)
    while True:
        fd: int | None = None
        try:
            fd = os.open(str(lock_path), flags, 0o600)
            st_fd = os.fstat(fd)
            if not stat_mod.S_ISREG(st_fd.st_mode):
                os.close(fd)
                return None, "lock_not_regular_file"
            if hasattr(os, "getuid") and st_fd.st_uid != os.getuid():
                os.close(fd)
                return None, "lock_unexpected_owner"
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
                return None, "lock_timeout"
            st_path = os.lstat(str(lock_path))
            if (
                stat_mod.S_ISREG(st_path.st_mode)
                and st_path.st_dev == st_fd.st_dev
                and st_path.st_ino == st_fd.st_ino
            ):
                return fd, "ok"
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except Exception:
                pass
            os.close(fd)
            if time.monotonic() >= deadline:
                return None, "lock_inode_mismatch"
            time.sleep(0.01)
        except Exception as exc:
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
            return None, f"lock_error:{type(exc).__name__}"


def resolve_min_tokens(model_name: str | None) -> int:
    policy = load_json(POLICY_PATH)
    families = policy.get("families") if isinstance(policy.get("families"), dict) else {}
    fam = classify_model(model_name)
    raw_cfg = families.get(fam) if isinstance(families.get(fam), dict) else families.get("default")
    cfg = dict(raw_cfg) if isinstance(raw_cfg, dict) else {}
    overrides = policy.get("user_overrides") if isinstance(policy.get("user_overrides"), dict) else {}
    for k in (fam, (model_name or "").strip()):
        if k and isinstance(overrides.get(k), dict):
            cfg.update(overrides[k])
    if os.environ.get("CONTEXT_GUARD_MIN_TOKENS"):
        val = _safe_int(os.environ.get("CONTEXT_GUARD_MIN_TOKENS"), -1)
        if val >= 0:
            return val
    return _safe_int(cfg.get("min_tokens"), 100000)


def verify_not_busy_in_store(
    agent: str,
    session_id: str,
    transcript_path: str | None,
    require_store_and_row: bool = False,
) -> tuple[bool, str]:
    """Read-only secondary verification that no background turn/subagent is active (fail-closed)."""
    if not transcript_path:
        if require_store_and_row:
            return False, "missing_transcript_store"
        return True, "no_transcript_store"
    tp = Path(transcript_path).expanduser()

    if agent == "antigravity":
        # Exact sibling layout: <agy-sessions>/<32hex>/brain/<convId>/.system_generated/logs/transcript[_full].jsonl
        if len(tp.parents) < 5:
            return (False, "agy:invalid_transcript_depth") if require_store_and_row else (True, "agy_ok")
        csdb = tp.parents[4] / "conversation_summaries.db"
        if csdb.is_symlink():
            return False, "agy:store_symlink"
        if not csdb.is_file():
            if require_store_and_row:
                return False, "agy:missing_store_db"
            return True, "agy_ok"
        try:
            db_st = csdb.lstat()
            if not stat_mod.S_ISREG(db_st.st_mode):
                return False, "agy:store_not_regular"
            if hasattr(os, "getuid") and db_st.st_uid != os.getuid():
                return False, "agy:store_unexpected_owner"
        except Exception as exc:
            return False, f"agy:store_stat_error:{type(exc).__name__}"

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(csdb.as_uri() + "?mode=ro", uri=True, timeout=0.5)
            cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
                if len(r) >= 2
            }
            has_waiting_col = "has_waiting_steps" in cols
            if has_waiting_col:
                row = conn.execute(
                    "SELECT not_fully_idle, has_waiting_steps, killed FROM conversation_summaries WHERE conversation_id = ?",
                    (session_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT not_fully_idle, 0, killed FROM conversation_summaries WHERE conversation_id = ?",
                    (session_id,),
                ).fetchone()
            if row is None:
                if require_store_and_row:
                    return False, "agy:missing_conversation_row"
                return True, "agy_ok"
            not_fully_idle, has_waiting, killed = row
            if not_fully_idle:
                return False, "agy:not_fully_idle"
            if has_waiting_col and has_waiting:
                return False, "agy:has_waiting_steps"
            if killed:
                return False, "agy:killed"
        except Exception as exc:
            return False, f"agy:store_read_error:{type(exc).__name__}"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return True, "agy_ok"

    if agent == "codex":
        codex_home: Path | None = None
        for parent in list(tp.parents)[:5]:
            if (parent / "state_5.sqlite").is_file() or (parent / "thread_history_1.sqlite").is_file():
                codex_home = parent
                break
        if codex_home is None:
            return True, "codex_home_not_found"

        th_db = codex_home / "thread_history_1.sqlite"
        if th_db.is_symlink():
            return False, "codex:thread_history_symlink"
        if th_db.is_file():
            conn = None
            try:
                conn = sqlite3.connect(th_db.as_uri() + "?mode=ro", uri=True, timeout=0.5)
                row = conn.execute(
                    "SELECT status, completed_at FROM thread_turns WHERE thread_id = ? ORDER BY rollout_ordinal DESC LIMIT 1",
                    (session_id,),
                ).fetchone()
                if row is not None and row[1] is None:
                    return False, f"codex:turn_in_progress({row[0]})"
            except Exception as exc:
                return False, f"codex:thread_history_error:{type(exc).__name__}"
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        st_db = codex_home / "state_5.sqlite"
        if st_db.is_symlink():
            return False, "codex:state_db_symlink"
        if st_db.is_file():
            conn = None
            try:
                conn = sqlite3.connect(st_db.as_uri() + "?mode=ro", uri=True, timeout=0.5)
                running = conn.execute(
                    "SELECT count(*) FROM thread_spawn_edges WHERE parent_thread_id = ? AND lower(coalesce(status,'')) = 'running'",
                    (session_id,),
                ).fetchone()
                if running and _safe_int(running[0], 0) > 0:
                    return False, f"codex:running_subagents({running[0]})"
            except Exception as exc:
                return False, f"codex:state_db_error:{type(exc).__name__}"
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
        return True, "codex_ok"

    return True, "generic_ok"


def _shorten(text: str, limit: int = 240) -> str:
    cleaned = re.sub(r"\s+", " ", redact_secrets(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def extract_incremental_signals(
    agent: str,
    transcript_path: str | None,
    cursor_offset: int,
    fallback_first_prompt: str,
    fallback_last_output: str,
    expected_tx_inode: str | None = None,
    expected_tx_size: int = 0,
) -> dict[str, Any]:
    """Read only bounded incremental bytes from transcript via O_NOFOLLOW fd without cold-reading full history."""
    out: dict[str, Any] = {
        "ok": True,
        "read_error": "",
        "new_cursor": max(0, cursor_offset),
        "user_turns": [],
        "assistant_turns": [],
        "touched_files": [],
        "constraints": [],
    }
    if not transcript_path:
        if fallback_first_prompt:
            out["user_turns"].append(_shorten(fallback_first_prompt, 240))
        if fallback_last_output:
            out["assistant_turns"].append(_shorten(fallback_last_output, 360))
        return out

    p = Path(transcript_path).expanduser()
    fd: int | None = None
    raw_bytes = b""
    start_pos = 0
    prev_byte_is_newline = True
    file_size = 0
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(p), flags)
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            out["ok"] = False
            out["read_error"] = "transcript_not_regular"
            return out
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            out["ok"] = False
            out["read_error"] = "transcript_unexpected_owner"
            return out
        actual_inode = f"{st.st_dev}:{st.st_ino}"
        if expected_tx_inode and actual_inode != expected_tx_inode:
            out["ok"] = False
            out["read_error"] = "transcript_inode_changed_before_read"
            return out
        file_size = st.st_size
        if expected_tx_size > 0 and file_size != expected_tx_size:
            out["ok"] = False
            out["read_error"] = "transcript_size_changed_before_read"
            return out
        if file_size <= 0:
            return out

        start_pos = cursor_offset if 0 < cursor_offset <= file_size else max(0, file_size - MAX_DELTA_BYTES)
        if file_size - start_pos > MAX_DELTA_BYTES:
            start_pos = file_size - MAX_DELTA_BYTES

        if start_pos > 0:
            os.lseek(fd, start_pos - 1, os.SEEK_SET)
            prev_ch = os.read(fd, 1)
            prev_byte_is_newline = prev_ch == b"\n"
        else:
            os.lseek(fd, 0, os.SEEK_SET)

        remaining = file_size - start_pos
        chunks: list[bytes] = []
        while remaining > 0:
            chunk = os.read(fd, min(16384, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw_bytes = b"".join(chunks)
    except Exception as exc:
        out["ok"] = False
        out["read_error"] = f"transcript_read_error:{type(exc).__name__}"
        return out
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass

    raw = raw_bytes.decode("utf-8", errors="ignore")
    lines = raw.splitlines()
    if start_pos > 0 and not prev_byte_is_newline and lines:
        # First line is partial because seek landed mid-line.
        lines = lines[1:]

    # Trim before last CHECKPOINT inside window so we keep only active post-compaction context.
    last_cp = -1
    for i, line in enumerate(lines):
        if '"CHECKPOINT"' in line:
            last_cp = i
    if last_cp >= 0:
        lines = lines[last_cp + 1 :]

    users: list[str] = []
    assistants: list[str] = []
    files_seen: list[str] = []
    constraints: list[str] = []
    parsed_any = False
    non_empty_lines = 0

    def add_file(fp: str) -> None:
        fp = fp.strip()
        if fp and fp not in files_seen and len(files_seen) < 16:
            files_seen.append(fp)

    def collect_constraints(text: str) -> None:
        for seg in re.split(r"[。；\n]+", text):
            seg_s = _shorten(seg, 140)
            if seg_s and CONSTRAINT_RE.search(seg_s) and seg_s not in constraints and len(constraints) < 6:
                constraints.append(seg_s)

    budget = MAX_EXCERPT_CHARS
    for line in lines:
        if not line.strip():
            continue
        non_empty_lines += 1
        if budget <= 0:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        parsed_any = True

        if agent == "antigravity":
            typ = obj.get("type")
            if typ == "USER_INPUT":
                txt = str(obj.get("content") or obj.get("text") or "")
                s = _shorten(txt, 240)
                if s:
                    users.append(s)
                    collect_constraints(txt)
                    budget -= len(s)
            elif typ == "PLANNER_RESPONSE":
                tcs = obj.get("tool_calls") or []
                if isinstance(tcs, list):
                    for tc in tcs:
                        if not isinstance(tc, dict):
                            continue
                        name = str(tc.get("name") or "")
                        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                        if name in ("edit_file", "write_file", "multi_replace_file_content", "replace_file_content"):
                            for key in ("Path", "TargetFile", "path"):
                                if isinstance(args.get(key), str):
                                    add_file(args[key])
                content = str(obj.get("content") or obj.get("response") or obj.get("text") or "")
                if content:
                    s = _shorten(content, 300)
                    if s:
                        assistants.append(s)
                        budget -= len(s)
            elif typ == "GENERIC":
                tname = str(obj.get("tool") or "")
                targs = obj.get("args") if isinstance(obj.get("args"), dict) else {}
                if tname in ("edit_file", "write_file", "multi_replace_file_content", "replace_file_content"):
                    for key in ("Path", "TargetFile", "path"):
                        if isinstance(targs.get(key), str):
                            add_file(targs[key])
        elif agent == "codex":
            typ = obj.get("type")
            pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            ptyp = pl.get("type")
            if typ == "response_item" and ptyp == "message":
                role = pl.get("role")
                parts = pl.get("content") or []
                texts = [
                    str(c.get("text") or "")
                    for c in parts
                    if isinstance(c, dict) and isinstance(c.get("text"), str)
                ]
                joined = " ".join(texts).strip()
                if role == "user" and joined:
                    s = _shorten(joined, 240)
                    users.append(s)
                    collect_constraints(joined)
                    budget -= len(s)
                elif role == "assistant" and joined:
                    s = _shorten(joined, 300)
                    assistants.append(s)
                    budget -= len(s)
            elif typ == "response_item" and ptyp == "function_call":
                name = str(pl.get("name") or "")
                if name in ("apply_patch", "write_file", "edit_file"):
                    raw_args = str(pl.get("arguments") or "")
                    for m in re.finditer(r"(?:Update|Add|Delete) File:\s*([^\n\"\\]+)", raw_args):
                        add_file(m.group(1))
            elif typ == "event_msg" and ptyp == "task_complete":
                last_msg = str(pl.get("last_agent_message") or "")
                if last_msg:
                    assistants.append(_shorten(last_msg, 360))

    if fallback_first_prompt and (not users or users[0] != _shorten(fallback_first_prompt, 240)):
        users.insert(0, _shorten(fallback_first_prompt, 240))
        collect_constraints(fallback_first_prompt)
    if fallback_last_output:
        last_s = _shorten(fallback_last_output, 360)
        if last_s and (not assistants or assistants[-1] != last_s):
            assistants.append(last_s)

    # Advance cursor ONLY when delta read succeeded and contained no pure-corrupt non-empty chunk.
    if non_empty_lines == 0 or parsed_any:
        out["new_cursor"] = start_pos + len(raw_bytes)
    else:
        out["ok"] = False
        out["read_error"] = "transcript_delta_unparseable"

    out["user_turns"] = users[-4:]
    out["assistant_turns"] = assistants[-3:]
    out["touched_files"] = files_seen
    out["constraints"] = constraints
    return out


def _read_git_head_no_subprocess(cwd: str) -> str:
    """Pure-Python read-only HEAD inspection (zero subprocesses, zero git config execution)."""
    try:
        cur = Path(cwd)
        for _ in range(8):
            dot_git = cur / ".git"
            if dot_git.is_symlink():
                return ""
            git_dir: Path | None = None
            if dot_git.is_dir():
                git_dir = dot_git
            elif dot_git.is_file():
                fd = os.open(str(dot_git), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                try:
                    raw = os.read(fd, 512).decode("utf-8", errors="ignore").strip()
                finally:
                    os.close(fd)
                if raw.startswith("gitdir:"):
                    cand = raw[len("gitdir:") :].strip()
                    p_gd = Path(cand) if os.path.isabs(cand) else (cur / cand)
                    real_gd, err = resolve_strict_no_symlink(str(p_gd), "dir")
                    if real_gd is not None and err == "ok":
                        git_dir = real_gd
            if git_dir is not None:
                head_file = git_dir / "HEAD"
                if head_file.is_symlink() or not head_file.is_file():
                    return ""
                fd = os.open(str(head_file), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                try:
                    head_txt = os.read(fd, 256).decode("utf-8", errors="ignore").strip()
                finally:
                    os.close(fd)
                if head_txt.startswith("ref: refs/heads/"):
                    return head_txt[len("ref: refs/heads/") :].strip()[:120]
                if re.fullmatch(r"[0-9a-f]{7,40}", head_txt):
                    return f"detached:{head_txt[:12]}"
                return ""
            if cur.parent == cur:
                break
            cur = cur.parent
    except Exception:
        return ""
    return ""


def collect_git_snapshot(cwd: str | None, allow_subprocess: bool = True) -> tuple[str, list[str]]:
    if not cwd:
        return "", []
    if not allow_subprocess:
        # Automatic path NEVER spawns git so repo/user git config cannot invoke external helpers.
        return _read_git_head_no_subprocess(cwd), []
    safe_env = {
        "HOME": str(Path.home()),
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }
    git_safe = [
        "/usr/bin/git",
        "-c", "core.fsmonitor=false",
        "-c", "core.hooksPath=/dev/null",
        "-c", "core.pager=cat",
        "-c", "diff.external=",
        "-c", "core.sshCommand=/usr/bin/false",
        "-C", cwd,
    ]
    try:
        inside = subprocess.run(
            [*git_safe, "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=1.2,
            env=safe_env,
        )
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return "", []
        branch = subprocess.run(
            [*git_safe, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=1.2,
            env=safe_env,
        ).stdout.strip()
        status_lines = subprocess.run(
            [*git_safe, "status", "--short"],
            capture_output=True,
            text=True,
            timeout=1.5,
            env=safe_env,
        ).stdout.splitlines()
        return branch, status_lines[:15]
    except Exception:
        return "", []


def render_handoff_markdown(
    session_key: str,
    agent: str,
    session_id: str,
    cwd: str,
    model: str,
    watermark: str,
    turn_seq: int,
    generated_at: str,
    signals: dict[str, Any],
    git_branch: str,
    git_status: list[str],
    transcript_path: str,
    git_status_checked: bool = True,
) -> str:
    goal = signals["user_turns"][0] if signals["user_turns"] else "延续当前会话未完成任务"
    title = _shorten(goal, 60)
    constraints = signals["constraints"] or ["严格遵守本会话既有负向约束与仓库只读/不跑单测编译规范。"]
    touched = signals["touched_files"]
    recent_users = signals["user_turns"][-3:]
    recent_asst = signals["assistant_turns"][-2:]

    lines: list[str] = [
        "<!-- auto-handoff-meta",
        f"session_key: {session_key}",
        f"agent: {agent}",
        f"session_id: {session_id}",
        f"cwd: {cwd}",
        f"watermark: {watermark}",
        f"turn_seq: {turn_seq}",
        f"cursor_offset: {int(signals.get('new_cursor') or 0)}",
        f"generated_at: {generated_at}",
        "mode: deterministic-incremental",
        "-->",
        "",
        f"# Handoff: {title}",
        "",
        f"- 时间: {generated_at}",
        f"- 来源 Agent / 工作目录: `{agent}` / `{cwd or 'unknown'}`",
        f"- 模型 / 活动版本: `{model or 'unknown'}` / `turn_seq={turn_seq}`",
        f"- 目标与完成标准: {goal}",
        "",
        "## 1. 不可违反的负向约束（原样保留）",
    ]
    for c in constraints[:5]:
        lines.append(f"- {c}")

    lines.extend([
        "",
        "## 2. 真实磁盘现场",
        f"- 仓库 / 分支: `{cwd or 'N/A'}` / `{git_branch or '非 Git 仓库'}`",
    ])
    if git_status:
        lines.append("- 未提交改动（`git status --short` 截断前 15 项）:")
        for st in git_status[:10]:
            lines.append(f"  - `{st}`")
    elif not git_status_checked:
        lines.append("- 未提交状态: 自动模式未调用 `git` 子进程（恢复会话后请按需核查工作区）")
    else:
        lines.append("- 未提交状态: clean（或非 Git 仓库）")
    if touched:
        lines.append("- 近期工具触及文件:")
        for fp in touched[:8]:
            lines.append(f"  - `{fp}`")

    lines.extend(["", "## 3. 已确认事实与最近进展（增量提取，未冷读旧历史）"])
    for u in recent_users:
        lines.append(f"- 用户诉求: {u}")
    for a in recent_asst:
        lines.append(f"- 最近结论: {a}")

    lines.extend([
        "",
        "## 4. 已证伪 / 失败路径与原始转录线索",
        f"- 原始会话转录路径（仅在缺细节时按需局部查核）: `{transcript_path or 'N/A'}`",
        "",
        "## 5. 下一步第一条具体指令",
        "1. 先核对第 2 节真实磁盘现场与第 1 节负向约束，确认当前代码/配置状态与最近结论一致。",
        "2. 基于第 3 节最近结论继续推进当前未完成步骤，避免重复已完成探索。",
    ])
    return "\n".join(lines[:80]) + "\n"


def _is_positive_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val > 0


def validate_state_for_write(
    state: dict[str, Any],
    session_key: str,
    key_agent: str,
    require_idle_sec: int,
    expected_turn_seq: int | None,
    expected_watermark: str | None,
    expected_idle_since_ts: float | None,
    expected_orca_session_id: str | None,
    expected_cwd: str | None,
    expected_transcript_path: str | None,
    expected_transcript_inode: str | None,
    expected_input_epoch: int | None,
    force_ignore_tokens: bool,
    require_trusted_orca: bool,
    now: float,
) -> tuple[bool, str, dict[str, Any]]:
    if require_trusted_orca and require_idle_sec < DEFAULT_IDLE_SEC:
        return False, f"require_idle_sec_too_low:{require_idle_sec}<{DEFAULT_IDLE_SEC}", {}

    if expected_idle_since_ts is not None and not math.isfinite(expected_idle_since_ts):
        return False, "invalid_expected_idle_since_ts", {}

    if state.get("is_human_session") is not True:
        return False, f"non_human:{state.get('non_human_reason', 'unknown')}", {}

    agent = str(state.get("agent") or "").strip()
    if agent != key_agent:
        return False, f"agent_mismatch:{agent}!={key_agent}", {}

    session_id = str(state.get("session_id") or "").strip()
    if not session_id or f"{key_agent}__{safe_session_key(session_id)}" != session_key:
        return False, "session_key_binding_mismatch", {}
    if state.get("session_key") is not None and str(state.get("session_key")) != session_key:
        return False, "explicit_session_key_mismatch", {}

    transcript_path = str(state.get("transcript_path") or "").strip()
    cwd = str(state.get("cwd") or "").strip()
    orca_sid = str(state.get("orca_session_id") or "").strip()

    if require_trusted_orca:
        if agent != "antigravity":
            return False, "agent_disabled_unproven_shared_server_identity", {}
        if state.get("orca_identity_conflict") is True:
            return False, "orca_identity_conflict", {}
        if (
            state.get("orca_surface") != "orca_chat"
            or state.get("orca_structured_session") is not True
            or state.get("orca_identity_source") != "antigravity_dedicated_acp_env"
        ):
            return False, "missing_trusted_orca_identity", {}
        if not ORCA_SESSION_UUID_RE.match(orca_sid):
            return False, "invalid_orca_session_id", {}
        if expected_orca_session_id is not None and orca_sid != expected_orca_session_id:
            return False, "orca_session_id_mismatch", {}
        real_cwd, cwd_err = resolve_strict_no_symlink(cwd, "dir")
        if real_cwd is None:
            return False, f"invalid_cwd:{cwd_err}", {}
        if expected_cwd is not None and str(real_cwd) != expected_cwd:
            return False, "cwd_mismatch", {}
        if BOTS_ROOT.is_symlink() or BOTS_ROOT.exists():
            real_bots, bots_err = resolve_strict_no_symlink(str(BOTS_ROOT), "dir")
            if real_bots is None:
                return False, f"invalid_bots_root:{bots_err}", {}
            if real_cwd == real_bots or real_bots in real_cwd.parents:
                return False, "cwd_in_bots_root", {}
        real_agy_root, agy_err = resolve_strict_no_symlink(str(ORCA_AGY_SESSIONS_ROOT), "dir")
        if real_agy_root is None:
            return False, f"invalid_agy_root:{agy_err}", {}
        real_tx, tx_err = resolve_strict_no_symlink(transcript_path, "file")
        if real_tx is None:
            return False, f"invalid_transcript:{tx_err}", {}
        if expected_transcript_path is not None and str(real_tx) != expected_transcript_path:
            return False, "transcript_path_mismatch", {}
        try:
            rel_parts = real_tx.relative_to(real_agy_root).parts
        except Exception:
            return False, "transcript_outside_agy_root", {}
        if (
            len(rel_parts) != 6
            or not AGY_APP_HASH_RE.match(rel_parts[0])
            or rel_parts[1] != "brain"
            or rel_parts[2] != session_id
            or rel_parts[3] != ".system_generated"
            or rel_parts[4] != "logs"
            or rel_parts[5] not in ("transcript_full.jsonl", "transcript.jsonl")
        ):
            return False, "transcript_agy_binding_mismatch", {}
        cwd = str(real_cwd)
        transcript_path = str(real_tx)
    else:
        if expected_orca_session_id is not None and orca_sid != expected_orca_session_id:
            return False, "orca_session_id_mismatch", {}
        if expected_cwd is not None and cwd != expected_cwd:
            return False, "cwd_mismatch", {}
        if expected_transcript_path is not None and transcript_path != expected_transcript_path:
            return False, "transcript_path_mismatch", {}

    if state.get("status") != "idle" or state.get("fully_idle") is not True:
        return False, f"not_fully_idle:{state.get('status')}", {}

    input_epoch = _safe_int(state.get("input_epoch"), 0)
    if expected_input_epoch is not None and input_epoch != expected_input_epoch:
        return False, "input_epoch_mismatch", {}

    turn_seq = state.get("turn_seq")
    completed_seq = state.get("last_completed_turn_seq")
    if not _is_positive_int(turn_seq) or not _is_positive_int(completed_seq) or turn_seq != completed_seq:
        return False, "incomplete_or_mismatched_turn_seq", {}
    if expected_turn_seq is not None and completed_seq != expected_turn_seq:
        return False, f"turn_seq_mismatch:{completed_seq}!={expected_turn_seq}", {}

    watermark = str(state.get("last_completed_watermark") or "").strip()
    if not watermark:
        return False, "missing_watermark", {}
    if expected_watermark is not None and watermark != expected_watermark:
        return False, "watermark_mismatch", {}

    existing_auto = state.get("auto_handoff") if isinstance(state.get("auto_handoff"), dict) else {}
    existing_wm = str(existing_auto.get("watermark") or "")
    if existing_wm == watermark:
        return False, "deduped", {"path": existing_auto.get("path")}
    if str(state.get("manual_handoff_watermark") or "") == watermark:
        return False, "manual_handoff_already_done", {}
    prev_handoff_seq = existing_auto.get("turn_seq")
    if _is_positive_int(prev_handoff_seq) and prev_handoff_seq > completed_seq:
        return False, "newer_handoff_exists", {}

    idle_since = _safe_float(state.get("idle_since_ts"), 0.0)
    if not math.isfinite(idle_since) or idle_since <= 0 or (now - idle_since) < require_idle_sec:
        return False, f"idle_too_short:{int(max(0.0, now - idle_since))}s<{require_idle_sec}s", {}
    if expected_idle_since_ts is not None and abs(idle_since - expected_idle_since_ts) > 1e-3:
        return False, "idle_since_ts_mismatch", {}

    enforce_due = require_trusted_orca or (require_idle_sec > 0 and not force_ignore_tokens)
    if enforce_due:
        if state.get("handoff_eligible") is not True:
            return False, "not_handoff_eligible", {}
        due_ts = _safe_float(state.get("handoff_due_ts"), 0.0)
        if not math.isfinite(due_ts) or due_ts <= 0 or now < due_ts:
            return False, "not_due_yet", {}

    model = str(state.get("last_model") or "")
    est_tokens = _safe_int(state.get("last_tokens"), 0)
    min_tokens = resolve_min_tokens(model)
    if (require_trusted_orca or not force_ignore_tokens) and est_tokens < min_tokens:
        return False, f"below_min_tokens:{est_tokens}<{min_tokens}", {}

    snap_tx_size = _safe_int(state.get("last_completed_tx_size"), 0)
    if require_trusted_orca and snap_tx_size <= 0:
        return False, "missing_last_completed_tx_size", {}

    tx_inode = ""
    tx_mtime = 0.0
    if transcript_path:
        tx_st, tx_stat_err = fstat_regular_no_symlink(Path(transcript_path).expanduser())
        if tx_st is None:
            return False, f"transcript_stat_failed:{tx_stat_err}", {}
        tx_inode = f"{tx_st.st_dev}:{tx_st.st_ino}"
        tx_mtime = float(tx_st.st_mtime)
        if expected_transcript_inode is not None and tx_inode != expected_transcript_inode:
            return False, "transcript_inode_mismatch", {}
        if enforce_due and snap_tx_size > 0 and tx_st.st_size != snap_tx_size:
            return False, "transcript_grew_since_stop", {}
        if require_idle_sec > 0 and (now - tx_mtime) < require_idle_sec:
            return False, "transcript_recently_modified", {}
    elif require_trusted_orca:
        return False, "missing_transcript_path", {}

    if enforce_due or require_idle_sec > 0:
        idle_ok, store_reason = verify_not_busy_in_store(
            agent,
            session_id,
            transcript_path or None,
            require_store_and_row=require_trusted_orca,
        )
        if not idle_ok:
            return False, f"store_busy:{store_reason}", {}

    return True, "ok", {
        "agent": agent,
        "session_id": session_id,
        "orca_session_id": orca_sid,
        "transcript_path": transcript_path,
        "tx_inode": tx_inode,
        "tx_mtime": tx_mtime,
        "cwd": cwd,
        "model": model,
        "snap_seq": completed_seq,
        "watermark": watermark,
        "idle_since": idle_since,
        "snap_tx_size": snap_tx_size,
        "input_epoch": input_epoch,
    }


def _parent_still_alive(expected_parent_pid: int | None) -> bool:
    if expected_parent_pid is None or expected_parent_pid <= 1:
        return True
    if os.getppid() != expected_parent_pid:
        return False
    try:
        os.kill(expected_parent_pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def run_once(
    session_key: str,
    require_idle_sec: int,
    expected_turn_seq: int | None,
    expected_watermark: str | None,
    expected_idle_since_ts: float | None,
    expected_orca_session_id: str | None,
    expected_cwd: str | None,
    expected_transcript_path: str | None,
    expected_transcript_inode: str | None,
    expected_input_epoch: int | None,
    expected_parent_pid: int | None,
    force_ignore_tokens: bool,
    require_trusted_orca: bool,
) -> dict[str, Any]:
    if os.environ.get("AUTO_HANDOFF_DISABLED") == "1":
        return {"ok": False, "status": "skipped", "reason": "AUTO_HANDOFF_DISABLED"}
    if _SIGTERM_RECEIVED or not _parent_still_alive(expected_parent_pid):
        return {"ok": False, "status": "aborted_race", "reason": "parent_or_signal_cancelled"}

    m_key = SESSION_KEY_RE.match(session_key or "")
    if not m_key or ".." in session_key:
        return {"ok": False, "status": "skipped", "reason": "invalid_session_key"}
    key_agent = m_key.group(1)

    if STATE_DIR.is_symlink():
        return {"ok": False, "status": "skipped", "reason": "state_dir_is_symlink"}
    state_path = STATE_DIR / f"{session_key}.json"
    state, load_reason = load_json_strict(state_path)
    if state is None:
        return {"ok": False, "status": "skipped", "reason": load_reason}

    now = time.time()
    ok, reason, info = validate_state_for_write(
        state=state,
        session_key=session_key,
        key_agent=key_agent,
        require_idle_sec=require_idle_sec,
        expected_turn_seq=expected_turn_seq,
        expected_watermark=expected_watermark,
        expected_idle_since_ts=expected_idle_since_ts,
        expected_orca_session_id=expected_orca_session_id,
        expected_cwd=expected_cwd,
        expected_transcript_path=expected_transcript_path,
        expected_transcript_inode=expected_transcript_inode,
        expected_input_epoch=expected_input_epoch,
        force_ignore_tokens=force_ignore_tokens,
        require_trusted_orca=require_trusted_orca,
        now=now,
    )
    if not ok:
        if reason == "deduped":
            return {"ok": True, "status": "deduped", "path": info.get("path")}
        if reason == "manual_handoff_already_done":
            return {"ok": True, "status": "skipped", "reason": reason}
        return {"ok": False, "status": "skipped", "reason": reason}

    agent = info["agent"]
    session_id = info["session_id"]
    orca_sid = info["orca_session_id"]
    transcript_path = info["transcript_path"]
    tx_inode = info["tx_inode"]
    tx_mtime = info["tx_mtime"]
    cwd = info["cwd"]
    model = info["model"]
    snap_seq = info["snap_seq"]
    watermark = info["watermark"]
    idle_since = info["idle_since"]
    snap_tx_size = info["snap_tx_size"]
    input_epoch = info["input_epoch"]

    cursor_offset = _safe_int(state.get("handoff_cursor_offset"), 0)
    signals = extract_incremental_signals(
        agent=agent,
        transcript_path=transcript_path or None,
        cursor_offset=cursor_offset,
        fallback_first_prompt=str(state.get("first_user_prompt") or ""),
        fallback_last_output=str(state.get("last_output_excerpt") or ""),
        expected_tx_inode=tx_inode or None,
        expected_tx_size=snap_tx_size,
    )
    if require_trusted_orca and not signals.get("ok"):
        return {
            "ok": False,
            "status": "aborted_race",
            "reason": str(signals.get("read_error") or "transcript_extract_failed"),
        }

    allow_git_subprocess = not require_trusted_orca
    git_branch, git_status = collect_git_snapshot(cwd or None, allow_subprocess=allow_git_subprocess)
    generated_at = datetime.now(TZ).isoformat(timespec="seconds")

    md = render_handoff_markdown(
        session_key=session_key,
        agent=agent,
        session_id=session_id,
        cwd=cwd,
        model=model,
        watermark=watermark,
        turn_seq=snap_seq,
        generated_at=generated_at,
        signals=signals,
        git_branch=git_branch,
        git_status=git_status,
        transcript_path=transcript_path,
        git_status_checked=allow_git_subprocess,
    )

    out_path = session_handoff_path(agent, session_key)
    lock_path = STATE_DIR / f"{session_key}.handoff.lock"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if STATE_DIR.is_symlink() or HANDOFF_DIR.is_symlink():
        return {"ok": False, "status": "error", "reason": "symlink_state_or_handoff_dir"}

    # Atomic commit guard: acquire inode-verified bounded flock shared with context-guard.py
    # and re-verify ALL bound objects + preconditions before committing.
    lock_fd, lock_err = acquire_verified_flock(lock_path, LOCK_TIMEOUT_SEC)
    if lock_fd is None:
        return {"ok": False, "status": "aborted_race", "reason": lock_err}

    try:
        if _SIGTERM_RECEIVED or not _parent_still_alive(expected_parent_pid):
            return {"ok": False, "status": "aborted_race", "reason": "parent_or_signal_cancelled"}

        latest, latest_err = load_json_strict(state_path)
        if latest is None:
            return {"ok": False, "status": "aborted_race", "reason": latest_err}

        commit_ok, commit_reason, commit_info = validate_state_for_write(
            state=latest,
            session_key=session_key,
            key_agent=key_agent,
            require_idle_sec=require_idle_sec,
            expected_turn_seq=snap_seq,
            expected_watermark=watermark,
            expected_idle_since_ts=idle_since,
            expected_orca_session_id=orca_sid if require_trusted_orca else expected_orca_session_id,
            expected_cwd=cwd if require_trusted_orca else expected_cwd,
            expected_transcript_path=transcript_path if require_trusted_orca else expected_transcript_path,
            expected_transcript_inode=tx_inode or expected_transcript_inode,
            expected_input_epoch=input_epoch,
            force_ignore_tokens=force_ignore_tokens,
            require_trusted_orca=require_trusted_orca,
            now=time.time(),
        )
        if not commit_ok:
            if commit_reason == "deduped":
                return {"ok": True, "status": "deduped", "path": commit_info.get("path")}
            if commit_reason == "manual_handoff_already_done":
                return {"ok": True, "status": "skipped", "reason": commit_reason}
            return {"ok": False, "status": "aborted_race", "reason": commit_reason}

        # Guard against stale pre-lock render if transcript object mtime changed.
        if transcript_path and abs(commit_info["tx_mtime"] - tx_mtime) > 1e-6:
            return {"ok": False, "status": "aborted_race", "reason": "transcript_mtime_changed_during_render"}

        # Crash-recovery & atomic dedup check against existing handoff file metadata.
        existing_meta, meta_status = parse_existing_handoff_meta(out_path)
        if existing_meta is None:
            return {"ok": False, "status": "error", "reason": meta_status}
        if meta_status == "ok" and existing_meta.get("session_key") == session_key:
            meta_wm = existing_meta.get("watermark", "")
            meta_seq = _safe_int(existing_meta.get("turn_seq"), 0)
            if meta_seq > snap_seq:
                return {"ok": False, "status": "aborted_race", "reason": "newer_handoff_file_exists"}
            if meta_wm == watermark and meta_seq == snap_seq:
                # Previous run crashed after replacing Markdown and before updating state.json:
                # reconcile state.json idempotently without rewriting Markdown.
                recovered_cursor = max(
                    _safe_int(latest.get("handoff_cursor_offset"), 0),
                    _safe_int(existing_meta.get("cursor_offset"), 0),
                )
                latest["handoff_cursor_offset"] = recovered_cursor
                latest["auto_handoff"] = {
                    "path": str(out_path),
                    "session_key": session_key,
                    "cwd": cwd,
                    "watermark": watermark,
                    "turn_seq": snap_seq,
                    "generated_at": existing_meta.get("generated_at") or generated_at,
                    "mode": existing_meta.get("mode") or "deterministic-incremental",
                }
                latest["handoff_eligible"] = False
                latest["handoff_due_ts"] = 0
                save_json_atomic(state_path, latest)
                return {"ok": True, "status": "deduped", "path": str(out_path), "recovered": True}

        if _SIGTERM_RECEIVED or not _parent_still_alive(expected_parent_pid):
            return {"ok": False, "status": "aborted_race", "reason": "parent_or_signal_cancelled"}

        write_text_atomic(out_path, md)
        latest["handoff_cursor_offset"] = _safe_int(signals.get("new_cursor"), cursor_offset)
        latest["auto_handoff"] = {
            "path": str(out_path),
            "session_key": session_key,
            "cwd": cwd,
            "watermark": watermark,
            "turn_seq": snap_seq,
            "generated_at": generated_at,
            "mode": "deterministic-incremental",
        }
        latest["handoff_eligible"] = False
        latest["handoff_due_ts"] = 0
        save_json_atomic(state_path, latest)
    except Exception as exc:
        return {"ok": False, "status": "error", "reason": f"commit_failed:{type(exc).__name__}"}
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            os.close(lock_fd)
        except Exception:
            pass

    return {
        "ok": True,
        "status": "written",
        "path": str(out_path),
        "watermark": watermark,
        "turn_seq": snap_seq,
    }


def main() -> int:
    try:
        signal.signal(signal.SIGTERM, _handle_sigterm)
    except Exception:
        pass
    try:
        parser = argparse.ArgumentParser(description="Single-shot same-session incremental handoff writer")
        parser.add_argument("--session-key", required=True, help="Context Guard session_key (<agent>__<safe_id>)")
        parser.add_argument("--require-idle-sec", type=int, default=DEFAULT_IDLE_SEC)
        parser.add_argument("--expected-turn-seq", type=int, default=None)
        parser.add_argument("--expected-watermark", type=str, default=None)
        parser.add_argument("--expected-idle-since-ts", type=float, default=None)
        parser.add_argument("--expected-orca-session-id", type=str, default=None)
        parser.add_argument("--expected-cwd", type=str, default=None)
        parser.add_argument("--expected-transcript-path", type=str, default=None)
        parser.add_argument("--expected-transcript-inode", type=str, default=None)
        parser.add_argument("--expected-input-epoch", type=int, default=None)
        parser.add_argument("--expected-parent-pid", type=int, default=None)
        parser.add_argument("--force-ignore-tokens", action="store_true")
        parser.add_argument("--require-trusted-orca", action="store_true")
        args = parser.parse_args()

        res = run_once(
            session_key=args.session_key,
            require_idle_sec=max(0, args.require_idle_sec),
            expected_turn_seq=args.expected_turn_seq,
            expected_watermark=args.expected_watermark,
            expected_idle_since_ts=args.expected_idle_since_ts,
            expected_orca_session_id=args.expected_orca_session_id,
            expected_cwd=args.expected_cwd,
            expected_transcript_path=args.expected_transcript_path,
            expected_transcript_inode=args.expected_transcript_inode,
            expected_input_epoch=args.expected_input_epoch,
            expected_parent_pid=args.expected_parent_pid,
            force_ignore_tokens=bool(args.force_ignore_tokens),
            require_trusted_orca=bool(args.require_trusted_orca),
        )
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        if code != 0:
            sys.stdout.write(json.dumps({"ok": False, "status": "error", "reason": f"arg_error:{code}"}, ensure_ascii=False) + "\n")
        return code
    except Exception as exc:
        res = {"ok": False, "status": "error", "reason": f"unhandled:{type(exc).__name__}"}
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
