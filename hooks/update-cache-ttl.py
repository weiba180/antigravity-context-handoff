#!/usr/bin/env python3
"""Calibrate per-model-family Prompt Cache TTLs from official baselines + local history.

Reads (read-only):
  - ~/.gemini/antigravity/pricing_ledger_v1.json (+ .journal.ndjson)
  - ~/Library/Application Support/orca/agy-sessions/*/conversations/*.db
  - ~/.codex/sessions/**/*.jsonl

Writes:
  - ~/.agents/hooks/cache_ttl_policy.json

Preserves any manual entries under `user_overrides` in the existing policy file.
"""

from __future__ import annotations

import glob
import json
import os
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

TZ = timezone(timedelta(hours=8))
POLICY_PATH = Path.home() / ".agents" / "hooks" / "cache_ttl_policy.json"

# Idle-gap buckets in minutes: (lo, hi)
BUCKETS = [
    (0, 1),
    (1, 3),
    (3, 5),
    (5, 10),
    (10, 15),
    (15, 30),
    (30, 60),
    (60, 180),
    (180, 999999),
]

# Official baselines + differentiated interception strategy per model family
OFFICIAL_BASELINES: dict[str, dict[str, Any]] = {
    "claude": {
        "display_name": "Anthropic Claude",
        "official_ttl_sec": 300,
        "official_note": "Anthropic 默认 ephemeral cache TTL 为 5 分钟（显式 1h 需额外配置与 2x 写入费）",
        "default_block_idle_sec": 300,
        "min_tokens": 60000,
        "min_ttl_sec": 240,
        "max_ttl_sec": 900,
        "strategy": "strict",
        "strategy_note": "短 TTL + 高冷重算成本，5 分钟以上即拦截",
    },
    "gemini-neon": {
        "display_name": "Gemini Neon / Carbon (高阶)",
        "official_ttl_sec": 300,
        "official_note": "Google 隐式缓存动态管理，Gemini 4+ 基准最低 5 分钟；实测 10 分钟后命中率明显衰减",
        "default_block_idle_sec": 600,
        "min_tokens": 80000,
        "min_ttl_sec": 300,
        "max_ttl_sec": 1800,
        "strategy": "strict",
        "strategy_note": "高单价 + 思考占比高，10 分钟以上即拦截",
    },
    "gemini-hydrogen": {
        "display_name": "Gemini Hydrogen / Helium (中轻阶)",
        "official_ttl_sec": 300,
        "official_note": "Google 隐式缓存动态管理，Gemini 4+ 基准最低 5 分钟",
        "default_block_idle_sec": 900,
        "min_tokens": 100000,
        "min_ttl_sec": 300,
        "max_ttl_sec": 1800,
        "strategy": "balanced",
        "strategy_note": "中等单价，15 分钟且大上下文时拦截",
    },
    "openai-gpt": {
        "display_name": "OpenAI / GPT",
        "official_ttl_sec": 1800,
        "official_note": "OpenAI 标准 Prompt Cache 默认 30 分钟；代理或高负载下 10~15 分钟可能衰减",
        "default_block_idle_sec": 900,
        "min_tokens": 100000,
        "min_ttl_sec": 600,
        "max_ttl_sec": 1800,
        "strategy": "balanced",
        "strategy_note": "结合官方 30m 与本地实测衰减点，默认 15 分钟拦截",
    },
    "deepseek": {
        "display_name": "DeepSeek / Doubao / GLM",
        "official_ttl_sec": 3600,
        "official_note": "本地实测 60 分钟内缓存命中率仍接近 100%，长周期才明显失效",
        "default_block_idle_sec": 3600,
        "min_tokens": 120000,
        "min_ttl_sec": 1800,
        "max_ttl_sec": 7200,
        "strategy": "relaxed",
        "strategy_note": "长缓存 + 低单价，60 分钟且超大上下文才拦截",
    },
    "default": {
        "display_name": "通用默认模型",
        "official_ttl_sec": 900,
        "official_note": "未匹配已知模型族时的保守默认值（15 分钟）",
        "default_block_idle_sec": 900,
        "min_tokens": 100000,
        "min_ttl_sec": 300,
        "max_ttl_sec": 1800,
        "strategy": "balanced",
        "strategy_note": "15 分钟 + 100k tokens 保守拦截",
    },
}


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


def _add_sample(stats: dict, family: str, dt_min: float, is_hit: bool) -> None:
    if dt_min < 0:
        return
    for lo, hi in BUCKETS:
        if lo <= dt_min < hi:
            stats[family][(lo, hi)][0 if is_hit else 1] += 1
            return


def scan_antigravity_ledger(stats: dict) -> int:
    base = Path.home() / ".gemini" / "antigravity"
    ledger_path = base / "pricing_ledger_v1.json"
    if not ledger_path.exists():
        return 0
    try:
        calls = dict(json.loads(ledger_path.read_text(encoding="utf-8")).get("calls", {}))
    except Exception:
        return 0
    jpath = base / "pricing_ledger_v1.journal.ndjson"
    if jpath.exists():
        try:
            with jpath.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        if "id" in rec and "call" in rec:
                            calls[rec["id"]] = rec["call"]
                    except Exception:
                        pass
        except Exception:
            pass

    by_cid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in calls.values():
        ts = c.get("timestamp")
        cid = c.get("cascadeId")
        if ts and cid:
            by_cid[cid].append(c)

    count = 0
    for lst in by_cid.values():
        lst.sort(key=lambda x: x["timestamp"])
        for prev, cur in zip(lst, lst[1:]):
            if prev.get("model") != cur.get("model"):
                continue
            prev_ctx = int(prev.get("inputTokens") or 0) + int(
                prev.get("cacheReadTokens") or prev.get("cacheTokens") or 0
            )
            if prev_ctx < 15000:
                continue
            cr = int(cur.get("cacheReadTokens") or cur.get("cacheTokens") or 0)
            inp = int(cur.get("inputTokens") or 0)
            if cr == 0 and inp < 15000:
                continue
            dt_min = (cur["timestamp"] - prev["timestamp"]) / 60000.0
            is_hit = cr > 0 and cr >= 0.3 * prev_ctx
            _add_sample(stats, classify_model(cur.get("model")), dt_min, is_hit)
            count += 1
    return count


def _read_varint(buf: bytes, i: int) -> tuple[int, int]:
    v = 0
    s = 0
    while i < len(buf):
        b = buf[i]
        i += 1
        v |= (b & 0x7F) << s
        if not (b & 0x80):
            return v, i
        s += 7
    return v, i


def _parse_pb_raw(buf: bytes) -> list[tuple[int, int, Any]]:
    i = 0
    out = []
    while i < len(buf):
        tag, i = _read_varint(buf, i)
        fn, wt = tag >> 3, tag & 7
        if fn == 0:
            break
        if wt == 0:
            v, i = _read_varint(buf, i)
            out.append((fn, 0, v))
        elif wt == 1:
            if i + 8 > len(buf):
                break
            out.append((fn, 1, buf[i : i + 8]))
            i += 8
        elif wt == 2:
            ln, i = _read_varint(buf, i)
            if i + ln > len(buf):
                break
            out.append((fn, 2, buf[i : i + ln]))
            i += ln
        elif wt == 5:
            if i + 4 > len(buf):
                break
            out.append((fn, 5, buf[i : i + 4]))
            i += 4
        else:
            break
    return out


def _get_first(fields: list[tuple[int, int, Any]], fn: int, wt: int) -> Any:
    for f, w, v in fields:
        if f == fn and w == wt:
            return v
    return None


def scan_orca_agy_sessions(stats: dict) -> int:
    base = Path.home() / "Library" / "Application Support" / "orca" / "agy-sessions"
    if not base.is_dir():
        return 0
    count = 0
    for dbp in base.glob("*/conversations/*.db"):
        try:
            conn = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
            step_ts: dict[int, float] = {}
            for idx, meta in conn.execute("SELECT idx, metadata FROM steps"):
                if not meta:
                    continue
                tb = _get_first(_parse_pb_raw(meta), 1, 2)
                if tb:
                    sec = _get_first(_parse_pb_raw(tb), 1, 0)
                    if sec and 1700000000 < sec < 2000000000:
                        step_ts[idx] = float(sec)
            prev = None
            for _, data in conn.execute("SELECT idx, data FROM gen_metadata ORDER BY idx"):
                inner_b = _get_first(_parse_pb_raw(data), 1, 2)
                if not inner_b:
                    continue
                inner = _parse_pb_raw(inner_b)
                usage_b = _get_first(inner, 4, 2)
                if not usage_b:
                    continue
                usage = _parse_pb_raw(usage_b)
                inp = _get_first(usage, 2, 0) or 0
                cr = _get_first(usage, 5, 0) or 0
                ml_b = _get_first(inner, 21, 2) or _get_first(inner, 19, 2)
                model = ml_b.decode("utf-8", "replace") if ml_b else ""
                step_idx = None
                for fn, wt, val in inner:
                    if fn == 20 and wt == 2:
                        ef = _parse_pb_raw(val)
                        kb = _get_first(ef, 1, 2)
                        vb = _get_first(ef, 2, 2)
                        if kb == b"last_step_index" and vb and vb.isdigit():
                            step_idx = int(vb)
                            break
                ts = step_ts.get(step_idx) if step_idx is not None else None
                if ts is None and step_idx is not None:
                    ts = step_ts.get(step_idx + 1)
                if ts is None:
                    continue
                ctx = inp + cr
                if prev and prev[3] == model and prev[1] >= 15000 and (cr > 0 or inp >= 15000):
                    dt_min = (ts - prev[0]) / 60.0
                    if dt_min > 0.01:
                        is_hit = cr > 0 and cr >= 0.3 * prev[1]
                        _add_sample(stats, classify_model(model), dt_min, is_hit)
                        count += 1
                if ctx >= 15000:
                    prev = (ts, ctx, cr, model)
            conn.close()
        except Exception:
            continue
    return count


def scan_codex_rollouts(stats: dict) -> int:
    files = sorted(glob.glob(str(Path.home() / ".codex" / "sessions" / "**" / "*.jsonl"), recursive=True))
    count = 0
    for fp in files[-200:]:
        try:
            model = ""
            prev = None
            with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if '"model"' in line and '"turn_context"' in line:
                        try:
                            m = (json.loads(line).get("payload") or {}).get("model")
                            if m:
                                model = str(m)
                        except Exception:
                            pass
                    if '"token_count"' not in line:
                        continue
                    try:
                        o = json.loads(line)
                    except Exception:
                        continue
                    ts_s = o.get("timestamp")
                    last = ((o.get("payload") or {}).get("info") or {}).get("last_token_usage")
                    if not ts_s or not last:
                        continue
                    try:
                        ts = datetime.fromisoformat(ts_s.replace("Z", "+00:00")).timestamp()
                    except Exception:
                        continue
                    inp = int(last.get("input_tokens") or 0)
                    cr = int(last.get("cached_input_tokens") or 0)
                    if inp < 15000:
                        prev = (ts, inp, cr, model)
                        continue
                    if prev and prev[3] == model and prev[1] >= 15000:
                        dt_min = (ts - prev[0]) / 60.0
                        if dt_min > 0.01:
                            is_hit = cr >= 0.3 * prev[1]
                            _add_sample(stats, classify_model(model), dt_min, is_hit)
                            count += 1
                    prev = (ts, inp, cr, model)
        except Exception:
            continue
    return count


def calibrate_family(family: str, base_cfg: dict[str, Any], bucket_counts: dict[tuple[int, int], list[int]]) -> dict[str, Any]:
    bucket_summary = {}
    empirical_drop_min = None
    total_samples = 0

    for lo, hi in BUCKETS:
        h, m = bucket_counts.get((lo, hi), [0, 0])
        n = h + m
        total_samples += n
        if n > 0:
            rate = round(h / n, 3)
            label = f"{lo}m-{hi}m" if hi < 999999 else f"{lo}m+"
            bucket_summary[label] = {"hit": h, "miss": m, "hit_rate": rate}
            # First idle bucket >= 3m with >= 5 samples where hit rate drops below 75%
            if empirical_drop_min is None and lo >= 3 and n >= 5 and rate < 0.75:
                empirical_drop_min = lo

    default_sec = int(base_cfg["default_block_idle_sec"])
    if empirical_drop_min is not None:
        emp_sec = empirical_drop_min * 60
        clamped = max(int(base_cfg["min_ttl_sec"]), min(int(base_cfg["max_ttl_sec"]), emp_sec))
        effective_sec = clamped
        source = f"empirical_drop_at_{empirical_drop_min}m (clamped within [{base_cfg['min_ttl_sec']//60}m, {base_cfg['max_ttl_sec']//60}m])"
    else:
        effective_sec = default_sec
        source = "official_baseline"

    return {
        "display_name": base_cfg["display_name"],
        "official_ttl_sec": base_cfg["official_ttl_sec"],
        "official_note": base_cfg["official_note"],
        "effective_block_idle_sec": effective_sec,
        "min_tokens": base_cfg["min_tokens"],
        "strategy": base_cfg["strategy"],
        "strategy_note": base_cfg["strategy_note"],
        "calibration_source": source,
        "empirical_samples": total_samples,
        "empirical_drop_min": empirical_drop_min,
        "buckets": bucket_summary,
    }


def main() -> int:
    stats: dict[str, dict[tuple[int, int], list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    n_agy = scan_antigravity_ledger(stats)
    n_orca = scan_orca_agy_sessions(stats)
    n_codex = scan_codex_rollouts(stats)

    existing_overrides: dict[str, Any] = {}
    if POLICY_PATH.exists():
        try:
            old = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
            if isinstance(old.get("user_overrides"), dict):
                existing_overrides = old["user_overrides"]
        except Exception:
            pass

    families = {}
    for fam, bcfg in OFFICIAL_BASELINES.items():
        families[fam] = calibrate_family(fam, bcfg, stats.get(fam, {}))

    now_dt = datetime.now(TZ)
    policy = {
        "schema_version": 1,
        "updated_at": now_dt.isoformat(timespec="seconds"),
        "updated_ts": int(time.time()),
        "confirm_window_sec": 600,
        "cooldown_sec": 600,
        "scan_summary": {
            "antigravity_ledger_pairs": n_agy,
            "orca_agy_pairs": n_orca,
            "codex_rollout_pairs": n_codex,
        },
        "families": families,
        "user_overrides": existing_overrides,
    }

    POLICY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = POLICY_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(policy, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, POLICY_PATH)
    print(f"Updated {POLICY_PATH} (agy={n_agy}, orca={n_orca}, codex={n_codex})")
    for fam, info in families.items():
        print(
            f"  {fam:16s}: block_idle={info['effective_block_idle_sec']//60:2d}m | "
            f"min_tokens={info['min_tokens']//1000:3d}k | samples={info['empirical_samples']:4d} | "
            f"src={info['calibration_source']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
