import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as esbuild from 'esbuild';

const UI_DIR = path.dirname(fileURLToPath(import.meta.url));
const ENTRY = path.join(UI_DIR, 'src', 'app.ts');
const OUT_HTML = path.join(UI_DIR, 'card.html');

const result = await esbuild.build({
  entryPoints: [ENTRY],
  bundle: true,
  minify: true,
  format: 'iife',
  target: ['es2020'],
  write: false,
});

const js = result.outputFiles[0].text.replace(/<\/script/gi, '<\\/script');

const html = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Auto Handoff</title>
  <style>
    :root {
      --hh-bg: var(--color-background-secondary, rgba(120, 125, 138, 0.06));
      --hh-surface: var(--color-background-primary, #ffffff);
      --hh-chip-bg: var(--color-background-tertiary, rgba(120, 125, 138, 0.11));
      --hh-fg: var(--color-text-primary, #1b1d22);
      --hh-muted: var(--color-text-secondary, #5f6672);
      --hh-subtle: var(--color-text-tertiary, #808795);
      --hh-border: var(--color-border-primary, rgba(120, 125, 138, 0.24));
      --hh-border-soft: var(--color-border-secondary, rgba(120, 125, 138, 0.15));
      --hh-accent: var(--color-text-info, #2563eb);
      --hh-ok-fg: var(--color-text-success, #15803d);
      --hh-ok-bg: var(--color-background-success, rgba(22, 163, 74, 0.13));
      --hh-warn-fg: var(--color-text-warning, #b45309);
      --hh-warn-bg: var(--color-background-warning, rgba(217, 119, 6, 0.13));
      --hh-err-fg: var(--color-text-danger, #b91c1c);
      --hh-err-bg: var(--color-background-danger, rgba(220, 38, 38, 0.12));
      --hh-font: var(--font-sans, -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, sans-serif);
      --hh-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }

    :root[data-theme="dark"] {
      --hh-bg: var(--color-background-secondary, rgba(255, 255, 255, 0.04));
      --hh-surface: var(--color-background-primary, #181a1f);
      --hh-chip-bg: var(--color-background-tertiary, rgba(255, 255, 255, 0.08));
      --hh-fg: var(--color-text-primary, #eceef2);
      --hh-muted: var(--color-text-secondary, #a3a9b5);
      --hh-subtle: var(--color-text-tertiary, #7f8694);
      --hh-border: var(--color-border-primary, rgba(255, 255, 255, 0.14));
      --hh-border-soft: var(--color-border-secondary, rgba(255, 255, 255, 0.09));
      --hh-accent: var(--color-text-info, #60a5fa);
      --hh-ok-fg: var(--color-text-success, #4ade80);
      --hh-ok-bg: var(--color-background-success, rgba(34, 197, 94, 0.16));
      --hh-warn-fg: var(--color-text-warning, #fbbf24);
      --hh-warn-bg: var(--color-background-warning, rgba(245, 158, 11, 0.16));
      --hh-err-fg: var(--color-text-danger, #f87171);
      --hh-err-bg: var(--color-background-danger, rgba(239, 68, 68, 0.16));
    }

    [hidden] { display: none !important; }
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      background: transparent;
      color: var(--hh-fg);
      font-family: var(--hh-font);
      font-size: 13px;
      line-height: 1.45;
      -webkit-font-smoothing: antialiased;
    }

    .card {
      margin: 2px 0;
      padding: 12px 14px;
      border-radius: 12px;
      background: var(--hh-bg);
      border: 1px solid var(--hh-border);
      display: flex;
      flex-direction: column;
      gap: 9px;
    }

    .header {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 10px;
    }

    .title-group {
      min-width: 0;
      flex: 1;
      display: flex;
      flex-direction: column;
      gap: 2px;
    }

    .eyebrow {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 11px;
      font-weight: 600;
      letter-spacing: 0.02em;
      color: var(--hh-muted);
    }

    .eyebrow-dot {
      width: 6px;
      height: 6px;
      border-radius: 999px;
      background: var(--hh-ok-fg);
      flex-shrink: 0;
    }

    .card-title {
      font-size: 13.5px;
      font-weight: 600;
      color: var(--hh-fg);
      line-height: 1.35;
      overflow: hidden;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
    }

    .safe-pill {
      flex-shrink: 0;
      display: inline-flex;
      align-items: center;
      padding: 2.5px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 500;
      color: var(--hh-ok-fg);
      background: var(--hh-ok-bg);
      border: 1px solid color-mix(in srgb, var(--hh-ok-fg) 22%, transparent);
      white-space: nowrap;
    }

    .meta-row {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
    }

    .meta-chip {
      padding: 1.5px 7px;
      border-radius: 6px;
      font-size: 11px;
      color: var(--hh-muted);
      background: var(--hh-chip-bg);
      max-width: 100%;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    .meta-chip.mono {
      font-family: var(--hh-mono);
      font-size: 10.5px;
    }

    .meta-chip.cache-warm {
      color: var(--hh-ok-fg);
      background: var(--hh-ok-bg);
      border: 1px solid color-mix(in srgb, var(--hh-ok-fg) 22%, transparent);
    }

    .meta-chip.cache-cold {
      color: var(--hh-warn-fg);
      background: var(--hh-warn-bg);
      border: 1px solid color-mix(in srgb, var(--hh-warn-fg) 26%, transparent);
    }

    .file-row {
      display: flex;
      align-items: center;
      gap: 6px;
      padding: 6px 10px;
      border-radius: 8px;
      background: var(--hh-surface);
      border: 1px solid var(--hh-border-soft);
      min-width: 0;
    }

    .file-label {
      font-size: 11.5px;
      color: var(--hh-muted);
      flex-shrink: 0;
    }

    .file-link {
      font-family: var(--hh-mono);
      font-size: 11.5px;
      font-weight: 500;
      color: var(--hh-accent);
      text-decoration: none;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      flex-shrink: 0;
      max-width: 65%;
    }

    .file-link:hover {
      text-decoration: underline;
    }

    .file-path-hint {
      font-family: var(--hh-mono);
      font-size: 10.5px;
      color: var(--hh-subtle);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      margin-left: auto;
    }

    .actions {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 7px;
    }

    button {
      appearance: none;
      font-family: var(--hh-font);
      font-size: 12px;
      font-weight: 500;
      line-height: 1;
      padding: 7px 11px;
      border-radius: 8px;
      border: 1px solid var(--hh-border);
      background: var(--hh-surface);
      color: var(--hh-fg);
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      transition: opacity 0.14s ease, border-color 0.14s ease, background 0.14s ease, transform 0.06s ease;
    }

    button:hover:not(:disabled) {
      border-color: color-mix(in srgb, var(--hh-fg) 32%, transparent);
      opacity: 0.94;
    }

    button:active:not(:disabled) {
      transform: scale(0.985);
    }

    button:disabled {
      opacity: 0.5;
      cursor: not-allowed;
    }

    button.primary {
      background: #2563eb;
      border-color: #2563eb;
      color: #ffffff;
      font-weight: 600;
    }

    button.primary:hover:not(:disabled) {
      background: #1d4ed8;
      border-color: #1d4ed8;
    }

    button[data-state="ok"],
    button.primary[data-state="ok"] {
      color: var(--hh-ok-fg);
      border-color: color-mix(in srgb, var(--hh-ok-fg) 42%, transparent);
      background: var(--hh-ok-bg);
    }

    .status-bar {
      padding: 6px 10px;
      border-radius: 7px;
      font-size: 11.5px;
      border: 1px solid var(--hh-border-soft);
      background: var(--hh-chip-bg);
      color: var(--hh-muted);
    }
    .status-bar.ok {
      color: var(--hh-ok-fg);
      background: var(--hh-ok-bg);
      border-color: color-mix(in srgb, var(--hh-ok-fg) 24%, transparent);
    }
    .status-bar.err {
      color: var(--hh-err-fg);
      background: var(--hh-err-bg);
      border-color: color-mix(in srgb, var(--hh-err-fg) 24%, transparent);
    }
    .status-bar.info {
      color: var(--hh-accent);
      background: color-mix(in srgb, var(--hh-accent) 10%, transparent);
      border-color: color-mix(in srgb, var(--hh-accent) 24%, transparent);
    }
  </style>
</head>
<body>
  <div class="card">
    <div class="header">
      <div class="title-group">
        <div class="eyebrow">
          <span class="eyebrow-dot" aria-hidden="true"></span>
          <span>Auto Handoff · 热缓存总结</span>
        </div>
        <div id="card-title" class="card-title">正在生成交接单…</div>
      </div>
      <span class="safe-pill">继续对话将不再拦停</span>
    </div>

    <div id="meta-row" class="meta-row"></div>

    <div id="file-row" class="file-row" hidden>
      <span class="file-label">📄 交接单</span>
      <a id="file-link" class="file-link" href="#">handoff.md ↗</a>
      <span id="file-path-hint" class="file-path-hint"></span>
    </div>

    <div class="actions">
      <button id="btn-new-handoff" class="primary" type="button" disabled>🚀 Handoff 新开</button>
      <button id="btn-compact" type="button" disabled>🗜️ 一键压缩</button>
      <button id="btn-new-empty" type="button" disabled>✨ 新建 (/new)</button>
      <button id="btn-copy" type="button" disabled>📋 复制提示词</button>
    </div>

    <div id="status-bar" class="status-bar" hidden></div>
  </div>
  <script>${js}</script>
</body>
</html>
`;

await fs.writeFile(OUT_HTML, html, 'utf8');
console.log(`Built ${OUT_HTML} (${Buffer.byteLength(html, 'utf8')} bytes)`);
