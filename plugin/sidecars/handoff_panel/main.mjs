import { execFile } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { watch } from 'node:fs'
import {
  access,
  chmod,
  lstat,
  mkdir,
  readdir,
  readFile,
  stat,
  unlink,
} from 'node:fs/promises'
import http from 'node:http'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'

const HOME_DIR = os.homedir()
const HOOKS_DIR = path.join(HOME_DIR, '.agents', 'hooks')
const STATE_DIR = path.join(HOOKS_DIR, '.state')
const POLICY_PATH = path.join(HOOKS_DIR, 'cache_ttl_policy.json')
const AGY_BRAIN_ROOT = path.join(HOME_DIR, '.gemini', 'antigravity', 'brain')
const SIDECAR_DATA_DIR = path.join(
  HOME_DIR,
  '.gemini',
  'antigravity',
  'sidecar_data',
  'context-handoff',
  'handoff_panel'
)
const RELAY_SOCK_PATH = path.join(SIDECAR_DATA_DIR, 'relay.sock')
const PYTHON_PATH = process.env.PYTHON_BIN || '/usr/bin/python3'

const DEFAULT_IDLE_SEC = 600 // fallback when neither policy nor model family matches
const MIN_IDLE_SEC = 5
const MAX_IDLE_SEC = 7200
const COALESCE_MS = 80
const SCHEDULE_CUSHION_MS = 250
const MAX_SCHEDULE_DELAY_MS = 2 * 60 * 60 * 1000
const MAX_SUSPEND_GRACE_MS = 6 * 60 * 60 * 1000
const MAX_REARM_ATTEMPTS = 3
const MAX_STATE_BYTES = 256 * 1024

const FALLBACK_FAMILY_IDLE_SEC = {
  claude: 270,
  'gemini-neon': 900,
  'gemini-hydrogen': 900,
  'openai-gpt': 600,
  deepseek: 2700,
  default: DEFAULT_IDLE_SEC,
}

const AGY_STATE_FILE_RE = /^antigravity__([A-Za-z0-9][A-Za-z0-9._-]{0,127})\.json$/

function parseValidIdleSec(raw) {
  if (raw === null || raw === undefined || raw === '' || typeof raw === 'boolean') return null
  const num = Number(raw)
  if (Number.isFinite(num) && num >= MIN_IDLE_SEC && num <= MAX_IDLE_SEC) {
    return Math.floor(num)
  }
  return null
}

function classifyModel(modelName) {
  const ml = String(modelName || '').trim().toLowerCase()
  if (!ml) return 'default'
  if (ml.includes('claude') || ml.includes('sonnet') || ml.includes('opus') || ml.includes('haiku')) {
    return 'claude'
  }
  if ((ml.includes('neon') || ml.includes('carbon') || ml.includes('orchestrator') || ml.includes('pro')) && !ml.includes('gpt')) {
    return 'gemini-neon'
  }
  if (ml.includes('hydrogen') || ml.includes('helium') || ml.includes('flash') || ml.includes('gemini')) {
    return 'gemini-hydrogen'
  }
  if (ml.includes('gpt') || ml.includes('codex') || ml.includes('o1') || ml.includes('o3') || ml.includes('o4')) {
    return 'openai-gpt'
  }
  if (ml.includes('deepseek') || ml.includes('doubao') || ml.includes('glm') || ml.includes('kimi') || ml.includes('qwen')) {
    return 'deepseek'
  }
  return 'default'
}

async function readPolicyJson() {
  try {
    const st = await lstat(POLICY_PATH)
    if (!st.isFile() || st.isSymbolicLink() || st.size <= 0 || st.size > MAX_STATE_BYTES) {
      return null
    }
    const raw = await readFile(POLICY_PATH, 'utf8')
    const parsed = JSON.parse(raw)
    return isPlainObject(parsed) ? parsed : null
  } catch {
    return null
  }
}

async function resolveAutoHandoffConfig(state) {
  if (process.env.AUTO_HANDOFF_DISABLED === '1') {
    return { enabled: false, idleSec: DEFAULT_IDLE_SEC, source: 'env_disabled' }
  }
  const policy = await readPolicyJson()
  const ah = isPlainObject(policy?.auto_handoff) ? policy.auto_handoff : null
  if (ah && ah.enabled === false) {
    return { enabled: false, idleSec: DEFAULT_IDLE_SEC, source: 'policy_disabled' }
  }

  // Priority: env override > policy.auto_handoff.idle_sec > user_overrides > family > state > fallback
  const envVal = parseValidIdleSec(process.env.AUTO_HANDOFF_IDLE_SEC)
  if (envVal !== null) {
    return { enabled: true, idleSec: envVal, source: 'env' }
  }
  const globalVal = parseValidIdleSec(ah?.idle_sec)
  if (globalVal !== null) {
    return { enabled: true, idleSec: globalVal, source: 'policy_global' }
  }

  const rawModel = String(state?.last_model || '').trim()
  const family = classifyModel(rawModel)
  const overrides = isPlainObject(policy?.user_overrides) ? policy.user_overrides : null
  const exactOv = rawModel && isPlainObject(overrides?.[rawModel])
    ? parseValidIdleSec(overrides[rawModel].auto_handoff_idle_sec)
    : null
  if (exactOv !== null) {
    return { enabled: true, idleSec: exactOv, source: `override:${rawModel}` }
  }
  const famOv = isPlainObject(overrides?.[family])
    ? parseValidIdleSec(overrides[family].auto_handoff_idle_sec)
    : null
  if (famOv !== null) {
    return { enabled: true, idleSec: famOv, source: `override:${family}` }
  }
  const families = isPlainObject(policy?.families) ? policy.families : null
  const famPolicyVal = isPlainObject(families?.[family])
    ? parseValidIdleSec(families[family].auto_handoff_idle_sec)
    : null
  if (famPolicyVal !== null) {
    return { enabled: true, idleSec: famPolicyVal, source: `policy:${family}` }
  }
  const stateVal = parseValidIdleSec(state?.handoff_idle_sec)
  if (stateVal !== null) {
    return { enabled: true, idleSec: stateVal, source: 'state' }
  }
  const fallbackVal = FALLBACK_FAMILY_IDLE_SEC[family] ?? DEFAULT_IDLE_SEC
  return { enabled: true, idleSec: fallbackVal, source: `fallback:${family}` }
}

function formatIdleLabel(sec) {
  if (sec < 60) return `${sec} 秒`
  const m = Math.floor(sec / 60)
  const s = sec % 60
  return s > 0 ? `${m} 分 ${s} 秒` : `${m} 分钟`
}

function isPlainObject(v) {
  return Boolean(v) && typeof v === 'object' && !Array.isArray(v)
}

function isDesktopTranscript(txPath) {
  if (typeof txPath !== 'string' || !txPath) return false
  return txPath.startsWith(AGY_BRAIN_ROOT + path.sep)
}

function buildAutoHandoffTitle({ idleSec }) {
  const idleLabel = formatIdleLabel(idleSec)
  return `⏱️ 空闲已满 ${idleLabel} · 自动生成 Handoff 交接卡片`
}

function buildAutoHandoffTaskContent({ convId, token, idleSec }) {
  const title = buildAutoHandoffTitle({ idleSec })
  return (
    `${title}\n\n` +
    '[AUTO_HANDOFF_TASK] 请利用当前热缓存上下文，直接总结一份高质量会话交接单' +
    '（严格遵循 ~/.agents/skills/handoff/SKILL.md 的 5 段式结构，≤80 行，只写高信号已确认事实，严禁编造或泄漏敏感凭据）：\n' +
    '- 标题行：`# Handoff: <一句话任务标题>`，附时间、工作目录、目标与完成标准\n' +
    '- `## 1. 不可违反的负向约束（原样保留）`（含本轮明确不做/Exclusions 的范围边界）\n' +
    '- `## 2. 真实磁盘现场`（仓库/分支、已确认改动文件与关键行号、产出路径；若存在多目录/多端/衍生模板，显式标注多产物同步状态；被剪枝的重要历史文档可附 1 行冷档案路径索引）\n' +
    '- `## 3. 已确认事实与关键决策（带一手依据）`（重点保留历史关键决策、核心结论与用户拍板口径，用「结论 → 原因/已否决方案」写清源码里读不出来的业务规则、体验阈值与品味偏好；若上文已有前序交接单或压缩摘要，优先原样继承未过期决策与约束，防二次衰减）\n' +
    '- `## 4. 已证伪路径与未闭环项（防重踩 / 防误判）`（分开列出失败路径与当前未解报错/未验证项/待确认问题）\n' +
    '- `## 5. 下一步第一条具体指令`（1–3 条）\n\n' +
    '硬性约束：\n' +
    '1. 若本消息到达时用户刚刚发出新的对话指令，请忽略本自动交接任务并直接响应用户；\n' +
    '2. **不要调用任何其他工具**（禁止读文件、跑命令、搜代码），仅基于当前对话记忆总结；\n' +
    '3. **立即单次调用** `publish_handoff_card`（MCP server: `context-handoff_handoff`），参数：' +
    `\`title\`、\`markdown\`、\`slug\`（可选）、\`conversation_id: "${convId}"\`、\`request_token: "${token}"\`；\n` +
    '4. 若工具调用后仍需回复，仅回复「已生成交接卡」（≤10 字，严禁复述交接单内容）。'
  )
}

function callConversationService(method, body, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    const lsAddr = (process.env.ANTIGRAVITY_LS_ADDRESS || '').trim()
    const csrf = (process.env.ANTIGRAVITY_CSRF_TOKEN || '').trim()
    if (!lsAddr || !csrf) {
      reject(new Error('ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN missing'))
      return
    }
    const [host, portStr] = lsAddr.split(':')
    const port = Number(portStr)
    if (!host || !Number.isInteger(port) || port <= 0) {
      reject(new Error(`invalid LS address: ${lsAddr}`))
      return
    }
    const payload = Buffer.from(JSON.stringify(body || {}), 'utf8')
    const req = http.request(
      {
        host,
        port,
        path: `/product.v1.ConversationService/${method}`,
        method: 'POST',
        timeout: timeoutMs,
        headers: {
          'Content-Type': 'application/json',
          'Content-Length': String(payload.length),
          'Connect-Protocol-Version': '1',
          'x-antigravity-csrf-token': csrf,
        },
      },
      (res) => {
        const chunks = []
        res.on('data', (c) => chunks.push(c))
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf8')
          if (res.statusCode && res.statusCode >= 200 && res.statusCode < 300) {
            try {
              resolve(text ? JSON.parse(text) : {})
            } catch {
              resolve({ raw: text })
            }
          } else {
            reject(new Error(`HTTP ${res.statusCode}: ${text.slice(0, 240)}`))
          }
        })
      }
    )
    req.on('timeout', () => {
      req.destroy(new Error('ConversationService request timed out'))
    })
    req.on('error', reject)
    req.write(payload)
    req.end()
  })
}

async function resolveProjectIdForConv(conversationId) {
  if (!conversationId) return ''
  try {
    const data = await callConversationService('GetConversation', { conversationId }, 6000)
    const pid = data?.metadata?.projectId
    if (typeof pid === 'string' && pid.trim() && pid.trim() !== 'outside-of-project') {
      return pid.trim()
    }
  } catch {}
  try {
    const data = await execAgentApi(['get-conversation-metadata', conversationId], { timeoutMs: 8000 })
    const metaEvent = data?.response?.conversationMetadata || data?.response?.conversation_metadata
    const meta = metaEvent?.metadata || {}
    const pid = meta.projectId || meta.project_id || ''
    if (typeof pid === 'string' && pid.trim() && pid.trim() !== 'outside-of-project') {
      return pid.trim()
    }
  } catch {}
  return ''
}

async function handleRelayRequest(reqObj) {
  const op = String(reqObj?.op || '')
  if (op === 'ping') {
    return { ok: true, hasLs: Boolean(process.env.ANTIGRAVITY_LS_ADDRESS && process.env.ANTIGRAVITY_CSRF_TOKEN) }
  }
  if (op === 'create_conversation') {
    const sourceConvId = String(reqObj?.source_conv_id || '').trim()
    const prompt = String(reqObj?.prompt || '').trim()
    const title = String(reqObj?.title || '').trim()
    const model = String(reqObj?.model || '').trim() || 'pro'
    const fallbackModel = String(reqObj?.fallback_model || '').trim() || 'pro'
    const projectId = await resolveProjectIdForConv(sourceConvId)

    const buildBody = (targetModel) => {
      const b = { model: targetModel }
      if (projectId) b.projectId = projectId
      if (title) b.title = title.slice(0, 100)
      if (prompt) b.prompt = [{ text: prompt }]
      return b
    }

    let res
    let usedModel = model
    try {
      res = await callConversationService('CreateConversation', buildBody(model), 15000)
    } catch (err) {
      if (fallbackModel && fallbackModel !== model) {
        usedModel = fallbackModel
        res = await callConversationService('CreateConversation', buildBody(fallbackModel), 15000)
      } else {
        throw err
      }
    }
    const convId = String(res?.conversation?.id || '')
    if (!convId) {
      throw new Error('CreateConversation returned empty conversation.id')
    }
    return {
      ok: true,
      conversationId: convId,
      projectId,
      model: usedModel,
      empty: !prompt,
      via: 'sidecar_relay',
    }
  }
  if (op === 'rename_conversation') {
    const convId = String(reqObj?.conversation_id || '').trim()
    const title = String(reqObj?.title || '').trim().slice(0, 100)
    if (!convId) {
      throw new Error('conversation_id is required')
    }
    if (!title) {
      throw new Error('title is required')
    }
    const body = {
      conversationId: convId,
      annotations: { title },
    }
    let updated = null
    try {
      updated = await callConversationService('UpdateConversation', body, 10000)
    } catch (err) {
      const msg = String(err?.message || '')
      if (/404|not[\s_-]?found/i.test(msg)) {
        await new Promise((resolve) => setTimeout(resolve, 250))
        updated = await callConversationService('UpdateConversation', body, 10000)
      } else {
        throw err
      }
    }
    console.log(`[handoff-sidecar] renamed conversation ${convId} -> ${title}`)

    // Guard against async auto-title generation overwriting annotations.title
    // shortly after ui/message (target="new") creates an untitled conversation.
    const createMs = Date.parse(updated?.metadata?.createTime || '')
    if (Number.isFinite(createMs) && Date.now() - createMs < 30000) {
      const guardTimer = setTimeout(async () => {
        try {
          const cur = await callConversationService('GetConversation', { conversationId: convId }, 8000)
          const curTitle = String(cur?.annotations?.title || '').trim()
          if (curTitle !== title) {
            await callConversationService('UpdateConversation', body, 8000)
            console.log(
              `[handoff-sidecar] re-applied title for ${convId} (was overwritten to ${JSON.stringify(curTitle)})`
            )
          }
        } catch (err) {
          console.error(`[handoff-sidecar] title guard failed for ${convId}:`, err?.message || String(err))
        }
      }, 6000)
      if (typeof guardTimer.unref === 'function') guardTimer.unref()
    }

    return {
      ok: true,
      conversationId: convId,
      title,
      via: 'sidecar_relay',
    }
  }
  throw new Error(`unsupported relay op: ${op}`)
}

let relayServer = null

async function startRelayServer() {
  try {
    await mkdir(SIDECAR_DATA_DIR, { recursive: true })
    await unlink(RELAY_SOCK_PATH).catch(() => {})
    relayServer = net.createServer((sock) => {
      let buf = ''
      sock.setTimeout(15000)
      sock.on('timeout', () => sock.destroy())
      sock.on('error', () => {})
      sock.on('data', (chunk) => {
        buf += chunk.toString('utf8')
        if (buf.length > 262144) {
          sock.end(JSON.stringify({ ok: false, error: 'request_too_large' }) + '\n')
          return
        }
        const nl = buf.indexOf('\n')
        if (nl === -1) return
        const line = buf.slice(0, nl).trim()
        buf = ''
        ;(async () => {
          let parsed = null
          try {
            parsed = JSON.parse(line)
            const out = await handleRelayRequest(parsed)
            sock.end(JSON.stringify(out) + '\n')
          } catch (err) {
            console.error(
              `[handoff-sidecar] relay op=${parsed?.op || 'unknown'} error:`,
              err?.message || String(err)
            )
            sock.end(JSON.stringify({ ok: false, error: err?.message || String(err) }) + '\n')
          }
        })()
      })
    })
    relayServer.on('error', (err) => {
      console.error('[handoff-sidecar] relay server error:', err.message)
    })
    await new Promise((resolve, reject) => {
      relayServer.once('error', reject)
      relayServer.listen(RELAY_SOCK_PATH, () => {
        relayServer.removeListener('error', reject)
        resolve()
      })
    })
    await chmod(RELAY_SOCK_PATH, 0o600).catch(() => {})
    console.log(`[handoff-sidecar] relay socket ready at ${RELAY_SOCK_PATH}`)
  } catch (err) {
    console.error('[handoff-sidecar] failed to start relay socket:', err.message)
  }
}

function execAgentApi(args, { projectId, timeoutMs = 20000 } = {}) {
  return new Promise((resolve, reject) => {
    const exe = process.env.ANTIGRAVITY_AGENTAPI_EXE || 'agentapi'
    const execArgs = process.env.ANTIGRAVITY_AGENTAPI_EXE ? ['agentapi', ...args] : args
    const env = { ...process.env }
    if (projectId) {
      env.ANTIGRAVITY_PROJECT_ID = projectId
    }
    execFile(exe, execArgs, { env, timeout: timeoutMs, maxBuffer: 256 * 1024 }, (err, stdout, stderr) => {
      const text = (stdout || '').trim()
      if (err) {
        reject(new Error(text || (stderr || '').trim() || err.message))
        return
      }
      try {
        resolve(text ? JSON.parse(text) : {})
      } catch {
        resolve({ raw: text })
      }
    })
  })
}

async function readStateJson(sessionKey) {
  const filePath = path.join(STATE_DIR, `${sessionKey}.json`)
  try {
    const st = await lstat(filePath)
    if (!st.isFile() || st.isSymbolicLink() || st.size <= 0 || st.size > MAX_STATE_BYTES) {
      return null
    }
    const raw = await readFile(filePath, 'utf8')
    const parsed = JSON.parse(raw)
    return isPlainObject(parsed) ? parsed : null
  } catch {
    return null
  }
}

const FLOCK_PATCH_PY = `
import fcntl, json, os, secrets, stat as stat_mod, sys, time
state_dir, session_key, mode, payload_json = sys.argv[1:5]
payload = json.loads(payload_json)
state_path = os.path.join(state_dir, f"{session_key}.json")
lock_path = os.path.join(state_dir, f"{session_key}.handoff.lock")
flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
fd = os.open(lock_path, flags, 0o600)
try:
    deadline = time.monotonic() + 2.0
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                print(json.dumps({"ok": False, "reason": "lock_timeout"}))
                sys.exit(0)
            time.sleep(0.01)
    rfd = os.open(state_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        raw = os.read(rfd, 262144)
    finally:
        os.close(rfd)
    cur = json.loads(raw.decode("utf-8"))
    if mode == "arm":
        wm = payload["watermark"]
        if cur.get("status") != "idle" or cur.get("fully_idle") is not True:
            print(json.dumps({"ok": False, "reason": "not_idle"})); sys.exit(0)
        if cur.get("handoff_eligible") is not True:
            print(json.dumps({"ok": False, "reason": "not_eligible"})); sys.exit(0)
        if str(cur.get("last_completed_watermark") or "") != wm:
            print(json.dumps({"ok": False, "reason": "watermark_changed"})); sys.exit(0)
        if cur.get("card_pushed_watermark") == wm or cur.get("manual_handoff_watermark") == wm:
            print(json.dumps({"ok": False, "reason": "already_handled"})); sys.exit(0)
        if cur.get("auto_handoff_failed_watermark") == wm:
            print(json.dumps({"ok": False, "reason": "prev_failed"})); sys.exit(0)
        if isinstance(cur.get("auto_handoff_in_flight"), dict):
            print(json.dumps({"ok": False, "reason": "already_in_flight"})); sys.exit(0)
        cur["pending_auto_handoff"] = {
            "token": payload["token"],
            "watermark": wm,
            "turn_seq": int(cur.get("last_completed_turn_seq") or 0),
            "model": str(cur.get("last_model") or ""),
            "tokens": int(cur.get("last_tokens") or 0),
            "idle_sec": int(payload["idle_sec"]),
            "created_ts": float(payload["created_ts"]),
        }
    elif mode == "disarm":
        p = cur.get("pending_auto_handoff")
        if isinstance(p, dict) and p.get("token") == payload["token"]:
            cur.pop("pending_auto_handoff", None)
        else:
            print(json.dumps({"ok": True, "reason": "already_cleared"})); sys.exit(0)
    tmp = f"{state_path}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    wfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        data = json.dumps(cur, ensure_ascii=False).encode("utf-8")
        mv = memoryview(data)
        while mv:
            n = os.write(wfd, mv)
            mv = mv[n:]
        os.fsync(wfd)
    finally:
        os.close(wfd)
    os.replace(tmp, state_path)
    print(json.dumps({"ok": True}))
except Exception as e:
    print(json.dumps({"ok": False, "reason": str(e)}))
finally:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass
    os.close(fd)
`

function lockedPatch(sessionKey, mode, payload) {
  return new Promise((resolve) => {
    execFile(
      PYTHON_PATH,
      ['-B', '-c', FLOCK_PATCH_PY, STATE_DIR, sessionKey, mode, JSON.stringify(payload)],
      { timeout: 5000, maxBuffer: 65536 },
      (err, stdout) => {
        if (err) {
          resolve({ ok: false, reason: err.message })
          return
        }
        try {
          resolve(JSON.parse((stdout || '').trim()))
        } catch {
          resolve({ ok: false, reason: 'invalid_patch_output' })
        }
      }
    )
  })
}

async function triggerAutoHandoff(sessionKey, state, idleSec) {
  const convId = String(state.session_id || '').trim()
  const watermark = String(state.last_completed_watermark || '').trim()
  if (!convId || !watermark) {
    return { ok: false, reason: 'missing_conv_or_watermark' }
  }
  if (state.card_pushed_watermark === watermark) {
    return { ok: true, status: 'already_pushed' }
  }

  const token = randomBytes(6).toString('hex')
  const nowSec = Date.now() / 1000
  const projectId = (await resolveProjectIdForConv(convId)) || 'outside-of-project'

  const armRes = await lockedPatch(sessionKey, 'arm', {
    token,
    watermark,
    idle_sec: idleSec,
    created_ts: nowSec,
  })
  if (!armRes?.ok) {
    return { ok: false, reason: armRes?.reason || 'arm_failed' }
  }

  // Use agentapi send-message WITHOUT --as-user so Antigravity Desktop wakes up
  // the conversation via <SYSTEM_MESSAGE>, preserving the Desktop UI prefix cache
  // bucket (21 tools + 64 skills + <featured_plugins>) and the exact active model
  // instead of forking into agentapi's headless bucket or downgrading the model.
  const title = buildAutoHandoffTitle({ idleSec })
  const content = buildAutoHandoffTaskContent({ convId, token, idleSec })
  try {
    await execAgentApi(
      ['send-message', `--title=${title}`, convId, content],
      { projectId, timeoutMs: 20000 }
    )
    return { ok: true, status: 'triggered', projectId, token }
  } catch (err) {
    await lockedPatch(sessionKey, 'disarm', { token }).catch(() => {})
    return { ok: false, reason: err.message }
  }
}

// --- Event-driven 4m30s (270s) Idle Timer for Antigravity Desktop ---

const startedAtSec = Date.now() / 1000
let baselineReady = false
const startupBuffered = new Set()
const baselineByKey = new Map()
const coalesceTimers = new Map()
const armedTimers = new Map()
const settledVersions = new Set()
const queue = new Map()
let pumping = false
let totalTriggered = 0
let watcherRef = null

function parseAgyFilename(name) {
  if (typeof name !== 'string' || !name || name.includes('..') || name.includes('/')) return null
  const m = AGY_STATE_FILE_RE.exec(name)
  if (!m) return null
  return name.slice(0, -'.json'.length)
}

function versionIdOf(sessionKey, turnSeq, watermark) {
  return `${sessionKey}::${turnSeq}::${watermark}`
}

function cancelSession(sessionKey) {
  const existing = armedTimers.get(sessionKey)
  if (existing) {
    clearTimeout(existing.timer)
    armedTimers.delete(sessionKey)
  }
  queue.delete(sessionKey)
}

function isNewSinceStart(sessionKey, completedSeq, watermark, idleSinceTs) {
  if (!Number.isFinite(idleSinceTs) || idleSinceTs < startedAtSec) return false
  const base = baselineByKey.get(sessionKey)
  if (!base) return true
  return completedSeq > base.completedTurnSeq && watermark !== base.watermark
}

async function evaluateDesktopState(sessionKey, state) {
  if (!state || state.is_human_session !== true || state.agent !== 'antigravity') return null
  if (!isDesktopTranscript(state.transcript_path)) return null
  if (state.status !== 'idle' || state.fully_idle !== true) return null
  if (state.handoff_eligible !== true) return null
  if (isPlainObject(state.auto_handoff_in_flight)) return null

  const cfg = await resolveAutoHandoffConfig(state)
  if (!cfg.enabled) return null

  const turnSeq = Number(state.turn_seq)
  const completedSeq = Number(state.last_completed_turn_seq)
  const watermark = String(state.last_completed_watermark || '').trim()
  const idleSinceTs = Number(state.idle_since_ts)

  if (!watermark || !Number.isInteger(completedSeq) || completedSeq <= 0 || turnSeq !== completedSeq) {
    return null
  }
  const vid = versionIdOf(sessionKey, completedSeq, watermark)
  if (settledVersions.has(vid)) return null
  if (state.card_pushed_watermark === watermark) return null
  if (state.manual_handoff_watermark === watermark) return null
  if (state.auto_handoff_failed_watermark === watermark) return null
  if (state.auto_handoff?.watermark === watermark) return null
  if (!Number.isFinite(idleSinceTs) || idleSinceTs <= 0) return null
  if (!isNewSinceStart(sessionKey, completedSeq, watermark, idleSinceTs)) return null

  let txMtimeMs = 0
  try {
    const txSt = await stat(state.transcript_path)
    txMtimeMs = txSt.mtimeMs
  } catch {}

  const idleSec = cfg.idleSec
  return {
    sessionKey,
    turnSeq: completedSeq,
    watermark,
    versionId: vid,
    idleSinceTs,
    dueTs: idleSinceTs + idleSec,
    txMtimeMs,
    idleSec,
  }
}

function armTimer(info, rearmCount = 0, minDeadlineMs = 0) {
  if (settledVersions.has(info.versionId)) return
  const existing = armedTimers.get(info.sessionKey)
  if (existing && existing.versionId === info.versionId && rearmCount === 0 && minDeadlineMs <= existing.deadlineMs) {
    return
  }
  cancelSession(info.sessionKey)

  const idleMs = info.idleSec * 1000
  const deadlineMs = Math.max(
    info.idleSinceTs * 1000 + idleMs,
    info.dueTs * 1000,
    info.txMtimeMs ? info.txMtimeMs + idleMs : 0,
    minDeadlineMs
  )
  const delayMs = deadlineMs - Date.now()
  if (!Number.isFinite(delayMs) || delayMs > MAX_SCHEDULE_DELAY_MS) return

  const entry = { ...info, deadlineMs, rearmCount, timer: null }
  entry.timer = setTimeout(() => {
    void onTimerFire(entry)
  }, Math.max(0, Math.ceil(delayMs) + SCHEDULE_CUSHION_MS))
  armedTimers.set(info.sessionKey, entry)
}

async function onTimerFire(entry) {
  if (armedTimers.get(entry.sessionKey) !== entry) return
  const nowMs = Date.now()
  const rem = entry.deadlineMs - nowMs
  if (rem > 0) {
    if (entry.rearmCount < MAX_REARM_ATTEMPTS) {
      armTimer(entry, entry.rearmCount + 1, entry.deadlineMs)
    } else {
      armedTimers.delete(entry.sessionKey)
    }
    return
  }
  armedTimers.delete(entry.sessionKey)

  if (nowMs - entry.idleSinceTs * 1000 > MAX_SUSPEND_GRACE_MS) {
    settledVersions.add(entry.versionId)
    return
  }

  const state = await readStateJson(entry.sessionKey)
  const check = await evaluateDesktopState(entry.sessionKey, state)
  if (!check || check.versionId !== entry.versionId) return

  const idleMs = check.idleSec * 1000
  const freshDeadlineMs = Math.max(
    check.idleSinceTs * 1000 + idleMs,
    check.dueTs * 1000,
    check.txMtimeMs ? check.txMtimeMs + idleMs : 0
  )
  if (Date.now() < freshDeadlineMs) {
    if (entry.rearmCount < MAX_REARM_ATTEMPTS) {
      armTimer(check, entry.rearmCount + 1, freshDeadlineMs)
    }
    return
  }

  queue.set(entry.sessionKey, check)
  void pumpQueue()
}

async function pumpQueue() {
  if (pumping) return
  pumping = true
  try {
    while (queue.size > 0) {
      const first = queue.entries().next().value
      if (!first) break
      const [sessionKey, job] = first
      queue.delete(sessionKey)
      if (settledVersions.has(job.versionId)) continue

      const state = await readStateJson(sessionKey)
      const check = await evaluateDesktopState(sessionKey, state)
      if (!check || check.versionId !== job.versionId) continue

      const trigRes = await triggerAutoHandoff(sessionKey, state, check.idleSec)
      if (trigRes.ok && trigRes.status === 'triggered') {
        totalTriggered += 1
        console.log(
          `[handoff-sidecar] triggered LLM hot-cache handoff for ${state.session_id} (idle=${check.idleSec}s, total=${totalTriggered})`
        )
      } else {
        console.log(
          `[handoff-sidecar] trigger skipped for ${sessionKey}: ${trigRes.reason || trigRes.status}`
        )
      }
      settledVersions.add(job.versionId)
    }
  } finally {
    pumping = false
  }
}

async function reconcileFile(filename) {
  const sessionKey = parseAgyFilename(filename)
  if (!sessionKey) return
  const state = await readStateJson(sessionKey)
  if (!state) {
    cancelSession(sessionKey)
    return
  }
  const check = await evaluateDesktopState(sessionKey, state)
  if (!check) {
    if (state.status !== 'idle' || state.fully_idle !== true || state.handoff_eligible !== true) {
      cancelSession(sessionKey)
    }
    return
  }
  armTimer(check, 0)
}

function scheduleInspect(filename) {
  if (!parseAgyFilename(filename)) return
  const prev = coalesceTimers.get(filename)
  if (prev) clearTimeout(prev)
  const t = setTimeout(() => {
    coalesceTimers.delete(filename)
    void reconcileFile(filename)
  }, COALESCE_MS)
  coalesceTimers.set(filename, t)
}

async function startWatcher() {
  try {
    await access(STATE_DIR)
  } catch (err) {
    console.error('[handoff-sidecar] missing hooks state dir:', err.message)
    setTimeout(() => void startWatcher(), 5000)
    return
  }

  watcherRef = watch(STATE_DIR, { persistent: true }, (_ev, filename) => {
    if (!filename) return
    const name = String(filename)
    if (!parseAgyFilename(name)) return
    if (!baselineReady) {
      startupBuffered.add(name)
      return
    }
    scheduleInspect(name)
  })
  watcherRef.on('error', (err) => console.error('[handoff-sidecar] watcher error:', err.message))

  try {
    const entries = await readdir(STATE_DIR)
    for (const name of entries) {
      const skey = parseAgyFilename(name)
      if (!skey) continue
      const st = await readStateJson(skey)
      if (!st) continue
      const idleSinceTs = Number(st.idle_since_ts || 0)
      if (!startupBuffered.has(name) || !Number.isFinite(idleSinceTs) || idleSinceTs < startedAtSec) {
        baselineByKey.set(skey, {
          completedTurnSeq: Number(st.last_completed_turn_seq || 0),
          watermark: String(st.last_completed_watermark || ''),
        })
      }
    }
  } catch (err) {
    console.error('[handoff-sidecar] baseline scan error:', err.message)
  }
  baselineReady = true
  for (const name of startupBuffered) scheduleInspect(name)
  startupBuffered.clear()
  const bootPolicy = await readPolicyJson()
  const bootEnvIdle = parseValidIdleSec(process.env.AUTO_HANDOFF_IDLE_SEC)
  const bootGlobalIdle = parseValidIdleSec(bootPolicy?.auto_handoff?.idle_sec)
  const bootMode =
    bootEnvIdle !== null
      ? `env:${bootEnvIdle}s`
      : bootGlobalIdle !== null
        ? `fixed:${bootGlobalIdle}s`
        : 'per-model-policy'
  console.log(
    `[handoff-sidecar] LLM hot-cache timer ready (mode=${bootMode}, policy=${bootPolicy ? 'loaded' : 'default'}, baseline=${baselineByKey.size})`
  )
}

function shutdown() {
  try { watcherRef?.close() } catch {}
  try { relayServer?.close() } catch {}
  unlink(RELAY_SOCK_PATH).catch(() => {})
  for (const t of coalesceTimers.values()) clearTimeout(t)
  for (const e of armedTimers.values()) clearTimeout(e.timer)
  process.exit(0)
}
process.on('SIGTERM', shutdown)
process.on('SIGINT', shutdown)

void startRelayServer()
void startWatcher()
