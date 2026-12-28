import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';
import { z } from 'zod/v4';

interface HandoffCardData {
  title?: string;
  path?: string;
  filename?: string;
  displayPath?: string;
  generatedAt?: string;
  displayTime?: string;
  model?: string;
  modelDisplay?: string;
  tokens?: number;
  tokensLabel?: string;
  idleSec?: number;
  cacheTtlSec?: number;
  cacheExpiresAt?: number;
  cacheExpiresLabel?: string;
  conversationId?: string;
  resumePrompt?: string;
}

const app = new App({ name: 'context-handoff', version: '0.3.0' }, {});

const cardTitleEl = document.getElementById('card-title') as HTMLElement;
const cachePillEl = document.getElementById('cache-pill') as HTMLElement;
const metaRowEl = document.getElementById('meta-row') as HTMLElement;
const fileRowEl = document.getElementById('file-row') as HTMLElement;
const fileLinkEl = document.getElementById('file-link') as HTMLAnchorElement;
const filePathHintEl = document.getElementById('file-path-hint') as HTMLElement;
const btnNewHandoff = document.getElementById('btn-new-handoff') as HTMLButtonElement;
const btnCompact = document.getElementById('btn-compact') as HTMLButtonElement;
const btnNewEmpty = document.getElementById('btn-new-empty') as HTMLButtonElement;
const btnCopy = document.getElementById('btn-copy') as HTMLButtonElement;
const statusBarEl = document.getElementById('status-bar') as HTMLElement;

let currentData: HandoffCardData | null = null;
let copyTimer: number | undefined;
let compactTimer: number | undefined;
let cacheStatusTimer: number | undefined;
let newHandoffDone = false;

const AnyResultSchema = z.object({ isError: z.boolean().optional() }).passthrough();

function applyThemeFromContext() {
  const ctx = app.getHostContext();
  if (ctx?.theme) {
    applyDocumentTheme(ctx.theme);
  }
  if (ctx?.styles?.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  }
}

function setStatus(kind: 'ok' | 'err' | 'info' | '', msg: string) {
  if (!msg) {
    statusBarEl.hidden = true;
    statusBarEl.textContent = '';
    statusBarEl.className = 'status-bar';
    return;
  }
  statusBarEl.hidden = false;
  statusBarEl.textContent = msg;
  statusBarEl.className = `status-bar ${kind}`;
}

function fmtIdle(sec?: number): string {
  if (!sec || sec <= 0) return '';
  if (sec < 60) return `空闲 ${sec}s`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return s > 0 ? `空闲 ${m}m${s}s` : `空闲 ${m}m`;
}

function addMetaChip(text: string, mono = false): HTMLSpanElement {
  const span = document.createElement('span');
  span.className = mono ? 'meta-chip mono' : 'meta-chip';
  span.textContent = text;
  metaRowEl.appendChild(span);
  return span;
}

function formatExpiryLabel(expiresAt: number, fallback?: string): string {
  if (fallback) return fallback;
  const d = new Date(expiresAt * 1000);
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  return `${hh}:${mm}`;
}

function updateCacheExpiryPill(data: HandoffCardData) {
  window.clearInterval(cacheStatusTimer);
  cacheStatusTimer = undefined;

  const expiresAt = typeof data.cacheExpiresAt === 'number' && data.cacheExpiresAt > 0
    ? data.cacheExpiresAt
    : 0;
  if (!expiresAt) {
    cachePillEl.hidden = true;
    cachePillEl.textContent = '';
    cachePillEl.className = 'cache-pill';
    cachePillEl.title = '';
    return;
  }

  const label = formatExpiryLabel(expiresAt, data.cacheExpiresLabel);
  const ttlMin = typeof data.cacheTtlSec === 'number' && data.cacheTtlSec > 0
    ? Math.max(1, Math.round(data.cacheTtlSec / 60))
    : 0;
  cachePillEl.hidden = false;

  const refresh = () => {
    const expired = Date.now() / 1000 >= expiresAt;
    if (expired) {
      cachePillEl.className = 'cache-pill cache-cold';
      cachePillEl.textContent = `缓存约于 ${label} 过期`;
      cachePillEl.title = `已超过预计缓存窗口（${label}），继续在原窗口对话可能触发冷重算，建议点击「🚀 Handoff 新开」或压缩`;
      if (cacheStatusTimer !== undefined) {
        window.clearInterval(cacheStatusTimer);
        cacheStatusTimer = undefined;
      }
    } else {
      cachePillEl.className = 'cache-pill cache-warm';
      cachePillEl.textContent = `缓存约至 ${label}`;
      cachePillEl.title = ttlMin
        ? `本次热缓存总结已刷新上下文活跃时间（参考缓存约 ${ttlMin} 分钟），预计 ${label} 前继续对话大概率仍可命中热缓存`
        : `本次热缓存总结已刷新上下文活跃时间，预计 ${label} 前继续对话大概率仍可命中热缓存`;
    }
  };

  refresh();
  if (Date.now() / 1000 < expiresAt) {
    cacheStatusTimer = window.setInterval(refresh, 30000);
  }
}

function renderCard(data: HandoffCardData) {
  currentData = data;
  cardTitleEl.textContent = data.title || '会话交接单已生成';
  updateCacheExpiryPill(data);

  metaRowEl.textContent = '';
  const modelText = data.modelDisplay || data.model;
  if (modelText) addMetaChip(modelText);
  if (data.tokensLabel) addMetaChip(data.tokensLabel, true);
  const idleText = fmtIdle(data.idleSec);
  if (idleText) addMetaChip(idleText);
  if (data.displayTime) addMetaChip(data.displayTime, true);

  const hasPrompt = Boolean(data.resumePrompt);
  const hasPath = Boolean(data.path);

  if (hasPath) {
    const uri = data.path!.startsWith('file://') ? data.path! : `file://${data.path!}`;
    fileLinkEl.href = uri;
    fileLinkEl.title = data.displayPath || data.path!;
    fileLinkEl.textContent = `${data.filename || 'handoff.md'} ↗`;
    filePathHintEl.textContent = data.displayPath || data.path!;
    fileRowEl.hidden = false;
  } else {
    fileRowEl.hidden = true;
  }

  btnNewHandoff.disabled = !hasPrompt || newHandoffDone;
  btnCompact.disabled = false;
  btnNewEmpty.disabled = false;
  btnCopy.disabled = !hasPrompt;
}

function extractResultError(res: any): string {
  const txt = (res?.content || [])
    .filter((c: any) => c?.type === 'text' && typeof c.text === 'string')
    .map((c: any) => c.text)
    .join(' ');
  return txt || res?.structuredContent?.error || '';
}

async function copyTextViaServer(text: string): Promise<void> {
  const res = await app.callServerTool({
    name: 'copy_resume_prompt',
    arguments: { text },
  });
  if (res?.isError) {
    throw new Error(extractResultError(res) || '剪贴板写入失败');
  }
}

async function handleCopy() {
  const text = currentData?.resumePrompt;
  if (!text) return;
  btnCopy.disabled = true;
  try {
    await copyTextViaServer(text);
    btnCopy.textContent = '✓ 已复制';
    btnCopy.dataset.state = 'ok';
    setStatus('ok', '接力提示词已复制到系统剪贴板');
    window.clearTimeout(copyTimer);
    copyTimer = window.setTimeout(() => {
      btnCopy.textContent = '📋 复制提示词';
      btnCopy.dataset.state = '';
    }, 2000);
  } catch (err: any) {
    setStatus('err', `复制失败：${err?.message || String(err)}`);
  } finally {
    btnCopy.disabled = !currentData?.resumePrompt;
  }
}

async function handleStartHandoffChat() {
  const data = currentData;
  if (!data?.resumePrompt || newHandoffDone) return;
  btnNewHandoff.disabled = true;
  btnNewHandoff.textContent = '正在创建…';
  setStatus('info', '正在用 Handoff 创建新会话并带入接力提示词…');

  const caps = app.getHostCapabilities();
  const targetTitle = String(data.title || '').trim();
  let createdConvId = '';
  let lastErr = '';

  // Primary: native MCP App host extension target="new"
  if (caps?.message) {
    try {
      const msgRes: any = await app.request(
        {
          method: 'ui/message',
          params: {
            role: 'user',
            content: [{ type: 'text', text: data.resumePrompt }],
            _meta: {
              'com.google.antigravity/message': {
                target: 'new',
              },
            },
          },
        },
        AnyResultSchema,
      );
      if (!msgRes?.isError) {
        const meta = msgRes?._meta?.['com.google.antigravity/message'];
        createdConvId = String(meta?.conversationId || '');
        if (createdConvId && targetTitle) {
          try {
            await app.callServerTool({
              name: 'rename_conversation',
              arguments: {
                conversation_id: createdConvId,
                title: targetTitle,
              },
            });
          } catch {
            // best-effort: conversation was already created
          }
        }
        newHandoffDone = true;
        btnNewHandoff.textContent = '✓ 已新开接力';
        btnNewHandoff.dataset.state = 'ok';
        setStatus(
          'ok',
          createdConvId
            ? `已创建 Handoff 新会话（${createdConvId.slice(0, 8)}），可在左侧列表切换查看`
            : '已创建 Handoff 新会话并带入接力提示词，可在左侧列表查看',
        );
        return;
      }
      lastErr = 'host message returned isError';
    } catch (err: any) {
      lastErr = err?.message || String(err);
    }
  }

  // Fallback: app-only server tool (relays via sidecar to ConversationService)
  try {
    const res: any = await app.callServerTool({
      name: 'start_handoff_chat',
      arguments: {
        conversation_id: data.conversationId || '',
        resume_prompt: data.resumePrompt,
        title: targetTitle,
        model: data.model || '',
      },
    });
    if (res?.isError) {
      throw new Error(extractResultError(res) || '创建新会话失败');
    }
    createdConvId = String(res?.structuredContent?.conversationId || '');
    newHandoffDone = true;
    btnNewHandoff.textContent = '✓ 已新开接力';
    btnNewHandoff.dataset.state = 'ok';
    setStatus(
      'ok',
      createdConvId
        ? `已创建 Handoff 新会话（${createdConvId.slice(0, 8)}），可在左侧列表切换查看`
        : '已创建 Handoff 新会话并带入接力提示词，可在左侧列表查看',
    );
  } catch (err: any) {
    btnNewHandoff.disabled = false;
    btnNewHandoff.textContent = '🚀 Handoff 新开';
    const detail = err?.message || lastErr || '未知错误';
    setStatus('err', `新开会话失败：${detail}`);
  }
}

async function handleCompact() {
  btnCompact.disabled = true;
  try {
    await copyTextViaServer('/compact');
    btnCompact.textContent = '✓ 已复制 /compact';
    btnCompact.dataset.state = 'ok';
    setStatus('ok', '已复制 /compact 到剪贴板，在输入框按 ⌘V 回车即可触发压缩');
    window.clearTimeout(compactTimer);
    compactTimer = window.setTimeout(() => {
      btnCompact.textContent = '🗜️ 一键压缩';
      btnCompact.dataset.state = '';
    }, 2500);
  } catch (err: any) {
    setStatus('err', `复制 /compact 失败：${err?.message || String(err)}`);
  } finally {
    btnCompact.disabled = false;
  }
}

async function handleStartEmptyChat() {
  btnNewEmpty.disabled = true;
  btnNewEmpty.textContent = '正在新建…';
  setStatus('info', '正在新建空白会话…');
  try {
    const res: any = await app.callServerTool({
      name: 'start_empty_chat',
      arguments: {
        conversation_id: currentData?.conversationId || '',
        model: currentData?.model || '',
      },
    });
    if (res?.isError) {
      throw new Error(extractResultError(res) || '新建空白会话失败');
    }
    const newId = String(res?.structuredContent?.conversationId || '');
    btnNewEmpty.textContent = '✓ 已新建 /new';
    btnNewEmpty.dataset.state = 'ok';
    setStatus(
      'ok',
      newId
        ? `已新建空白会话（${newId.slice(0, 8)}），可在左侧列表直接打开`
        : '已新建空白会话，可在左侧列表查看',
    );
    window.setTimeout(() => {
      btnNewEmpty.disabled = false;
      btnNewEmpty.textContent = '✨ 新建 (/new)';
      btnNewEmpty.dataset.state = '';
    }, 2500);
  } catch (err: any) {
    btnNewEmpty.disabled = false;
    btnNewEmpty.textContent = '✨ 新建 (/new)';
    setStatus('err', `新建空白会话失败：${err?.message || String(err)}`);
  }
}

async function handleOpenFile(ev: MouseEvent) {
  ev.preventDefault();
  const pathStr = currentData?.path;
  if (!pathStr) return;
  const uri = pathStr.startsWith('file://') ? pathStr : `file://${pathStr}`;

  // Primary: open inside Antigravity native file preview pane
  try {
    const res: any = await app.request(
      {
        method: 'com.google.antigravity/toggle-aux-pane',
        params: { tabType: 'fileView', uri },
      },
      AnyResultSchema,
    );
    if (!res?.isError) {
      return;
    }
  } catch {
    // fall through to macOS default app
  }

  // Fallback: open via macOS `open`
  try {
    const res: any = await app.callServerTool({
      name: 'open_handoff_file',
      arguments: { path: pathStr },
    });
    if (res?.isError) {
      throw new Error(extractResultError(res) || '无法打开文件');
    }
    setStatus('ok', `已打开交接单：${currentData?.filename || pathStr}`);
  } catch (err: any) {
    setStatus('err', `打开文件失败：${err?.message || String(err)}`);
  }
}

btnNewHandoff.addEventListener('click', () => void handleStartHandoffChat());
btnCompact.addEventListener('click', () => void handleCompact());
btnNewEmpty.addEventListener('click', () => void handleStartEmptyChat());
btnCopy.addEventListener('click', () => void handleCopy());
fileLinkEl.addEventListener('click', (ev) => void handleOpenFile(ev));

// Register handlers BEFORE connect() so no notification is missed
app.ontoolinput = ({ arguments: args }: any) => {
  if (args?.title && !currentData) {
    cardTitleEl.textContent = String(args.title);
  }
};

app.ontoolresult = (result: any) => {
  if (result?.isError) {
    setStatus('err', extractResultError(result) || '生成交接卡片失败');
    return;
  }
  const sc = result?.structuredContent;
  if (sc && typeof sc === 'object') {
    renderCard(sc as HandoffCardData);
  }
};

app.onhostcontextchanged = (ctx) => {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function init() {
  await app.connect();
  applyThemeFromContext();
}

void init();
