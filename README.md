# Antigravity Context Handoff

> **面向 Antigravity Desktop（及跨端 Codex / Claude Code）的热缓存自动 Handoff 插件与 Context Guard 套件**
>
> 在各模型家族 Prompt Cache 即将衰减前的 **热缓存甜点窗口** 内（默认按模型自适应：Claude 4.5 分钟 / Gemini 15 分钟 / OpenAI 10 分钟 / DeepSeek 45 分钟，支持配置文件一键覆盖且热生效），自动借用原会话缓存总结一份结构化 5 段式交接单，并在对话内渲染一张紧凑的 **MCP App 内联交互卡片**——支持一键新开带标题的接力会话、一键复制接力提示词、一键复制 `/compact`、新建空白会话与原生侧栏预览交接单。

## 核心特性

- **按模型家族自适应的热缓存自动总结（零清缓存、零切模型）**：
  - 对话上下文达到阈值且完全空闲满对应模型家族的热缓存甜点时长时自动触发（无需配置开箱即用，也可在配置文件中随时覆写并热生效）。
  - 通过 `<SYSTEM_MESSAGE>` 唤醒原桌面会话，完整复用桌面端 Prompt Prefix 缓存桶与当前活跃模型，实测大上下文命中率 **96%–98.9%**，不会静默切模型。
  - `PostInvocation` Hook 在卡片输出完成后立刻终止本回合（严格单次 LLM 调用，不浪费第二轮），并锁定水位防止重复生卡。
- **紧凑内联 MCP App 交互卡片**：
  - 自动展示精确模型与思考深度标签（如 `Gemini 4 Neon (XHigh)`）、估算 Token 数、空闲时长与生成时间，并在右上角状态药丸**动态展示预计缓存失效时间**（自动 Handoff 命中缓存后会刷新上下文活跃时间，未过期前显示绿色 `缓存约至 HH:MM`，跨过预计窗口自动翻转为琥珀色 `缓存约于 HH:MM 过期`，辅助判断是否直接继续对话或换窗/压缩）。
  - **🚀 Handoff 新开**：新开同项目会话并**自动透传卡片总结标题**（含 6 秒异步自动标题防覆写保护）；默认提示词采用**「仅装载上下文待命」模式**——只读交接单 `.md` 承接背景与负向约束，严禁擅自读项目代码/跑命令/开干，用 2–3 句话确认后等你输入本次需求。
  - **📄 交接单链接**：优先在 Antigravity 原生侧栏预览（`toggle-aux-pane`），不支持时回退系统默认编辑器。
  - **🗜️ 一键压缩 / ✨ 新建 (/new) / 📋 复制提示词**：开箱即用的高频操作。
- **跨端共享交接目录与 Context Guard**：
  - 所有交接单统一落盘至 `~/.agents/handoffs/`（5 段式、≤80 行、自动脱敏常见凭据模式，不污染业务仓库 `git status`），Antigravity / Codex / Claude Code 可跨端接力。
  - 默认以 `passive` 模式运行（只做空闲追踪、自动卡片闭环与压缩后现场恢复，不打断正常对话）；按需开启 `CONTEXT_GUARD_MODE=block` 可在缓存过期后发消息前拦截提醒。
- **真正开箱即用**：
  - 仓库已内置预构建的单文件 `plugin/ui/card.html`，安装阶段**无需 `npm install` 或任何构建步骤**，执行 `./install.sh` 即可运行。

---

## 环境要求

- **macOS**（主要验证平台，剪贴板与侧栏打开依赖 `pbcopy` / `open`；Linux 亦支持核心插件与 Hooks）
- **Antigravity Desktop**（支持 Plugins / Sidecars / MCP Apps / Hooks）
- **Python 3.9+**（标准库零第三方依赖）
- **Node.js 18+**（Antigravity Sidecar 运行时自带）

---

## 快速开始（一键安装）

```bash
git clone https://github.com/weiba180/antigravity-context-handoff.git
cd antigravity-context-handoff
./install.sh
```

`install.sh` 会幂等且安全地完成以下操作（不会覆盖你已有的其他 Hooks 或策略配置）：
1. 安装 Antigravity 插件到 `~/.gemini/config/plugins/context-handoff/`
2. 安装 Hooks 脚本到 `~/.agents/hooks/`，并在缺失时初始化默认 `cache_ttl_policy.json`
3. 安装 `/handoff` Skill 到 `~/.agents/skills/handoff/SKILL.md`
4. 安全合并注册 `~/.gemini/config/hooks.json` 的 `context-guard` 节点（若存在 `~/.codex` / `~/.claude` 也会自动增量合并）
5. 若检测到运行中的 `handoff_panel` Sidecar 或 Antigravity LS，自动热重载生效（否则重启 Antigravity 即可）

### 安装参数

| 参数 | 说明 |
| --- | --- |
| `./install.sh` | 默认拷贝安装（适合普通用户，克隆目录可随时移动） |
| `./install.sh --link` | 软链开发模式（目标目录保持真实目录、单文件软链到本仓库，改仓库即生效） |
| `./install.sh --idle-sec <秒>` | 安装时直接写入全局固定的自动 Handoff 空闲秒数（如 `--idle-sec 900` 表示全部模型统一 15 分钟）；不传则按模型家族自适应 |
| `./install.sh --antigravity-only` | 仅注册 Antigravity Hooks，不修改 Codex / Claude Code 配置 |
| `./install.sh --with-ttl-launchd` | （macOS 可选）安装每日 04:30 自动校准 `cache_ttl_policy.json` 的 LaunchAgent |
| `./install.sh --no-reload` | 仅安装文件与配置，不重启正在运行的 Sidecar / MCP Server |

### 卸载

```bash
./uninstall.sh
```

卸载会自动清理插件、Hooks 注册项与脚本，**保留**你的 `~/.agents/handoffs/` 历史交接单与 `~/.agents/hooks/cache_ttl_policy.json`。

---

## 工作原理

```mermaid
flowchart LR
  A["回合结束 (Stop Hook)"] --> B["context-guard.py<br/>记录水位、模型与最新用户输入"]
  B --> C["handoff_panel Sidecar<br/>监听 state + policy，空闲满热缓存阈值"]
  C --> D["agentapi send-message<br/>&lt;SYSTEM_MESSAGE&gt; 热缓存唤醒"]
  D --> E["模型单次调用 publish_handoff_card<br/>写 ~/.agents/handoffs/*.md"]
  E --> F["内联 MCP App 卡片渲染"]
  E --> G["PostInvocation Hook<br/>立即终止回合 + Stop 锁死水位"]
  F --> H["点击「🚀 Handoff 新开」<br/>ui/message(target=new) + rename_conversation"]
```

### 关键工程细节

1. **避免双缓存桶隔离清缓存**：使用 `agentapi send-message`（**不加** `--as-user`）以 `<SYSTEM_MESSAGE>` 唤醒原会话，避免切入 headless 缓存桶导致 `cache_read_tokens = 0` 或静默切模型。
2. **防止中途插话导致重复生卡**：`Stop` 时从 transcript 同步最新 `USER_INPUT`，且 `PreInvocation` 在普通分支暂存新鲜 `pending_auto_handoff`（120s），`server.py` 凭 `request_token` 兜底锁定 `auto_handoff_in_flight`，确保每次空闲严格只生成 1 张卡片。
3. **新开会话标题透传**：MCP App 原生 `ui/message(target="new")` 不接收 `title` 字段，卡片在拿到新 `conversationId` 后通过 app-only 工具 `rename_conversation` 经 Sidecar 本地 Unix Socket (`relay.sock`) 调用 `ConversationService/UpdateConversation` 写入 `annotations.title`，并在 6 秒后对新会话补做一次只读校验，防止后台异步自动标题覆写。

---

## 配置项（配置文件热生效 + 环境变量兜底）

所有 Handoff 触发时间与模型缓存阈值统一存放在 **`~/.agents/hooks/cache_ttl_policy.json`**（未配置或缺少字段时自动回落内置默认值；修改保存后**无需重启 Antigravity 即热生效**）。

### 1. 按模型家族默认值（未配置时自动采用）

| 模型家族 | 默认自动 Handoff（`auto_handoff_idle_sec`） | 缓存失效参考阈值（`effective_block_idle_sec`） | 最小上下文（`min_tokens`） |
| --- | ---: | ---: | ---: |
| `claude` | **270s（4.5m）** | 300s（5m） | 60k |
| `gemini-neon` | **900s（15m）** | 1800s（30m） | 80k |
| `gemini-hydrogen` | **900s（15m）** | 1800s（30m） | 100k |
| `openai-gpt` | **600s（10m）** | 900s（15m） | 100k |
| `deepseek` | **2700s（45m）** | 3600s（60m） | 120k |
| `default` | **600s（10m）** | 900s（15m） | 100k |

### 2. 常见自定义配置示例（编辑 `~/.agents/hooks/cache_ttl_policy.json`）

- **所有模型统一固定为 10 分钟（或安装时直接跑 `./install.sh --idle-sec 600`）**：
  ```json
  "auto_handoff": {
    "enabled": true,
    "idle_sec": 600
  }
  ```
- **仅把 Gemini 改成 20 分钟、其他模型保持默认**（写入 `user_overrides`，自动校准时也会永久保留）：
  ```json
  "user_overrides": {
    "gemini-neon": {
      "auto_handoff_idle_sec": 1200
    }
  }
  ```
- **持久化暂停自动 Handoff**：将 `"auto_handoff": { "enabled": false }` 保存即可。

**覆盖优先级（高 → 低）**：
`AUTO_HANDOFF_IDLE_SEC` 环境变量 > `auto_handoff.idle_sec`（全局固定值） > `user_overrides.<模型ID或家族>.auto_handoff_idle_sec` > `families.<家族>.auto_handoff_idle_sec` > 内置默认。

### 3. 环境变量（可选，临时调试用）

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AUTO_HANDOFF_IDLE_SEC` | 读配置文件 | 临时覆盖自动交接空闲秒数（范围 `5–7200`） |
| `AUTO_HANDOFF_DISABLED` | `0` | 设为 `1` 可临时关闭自动 Handoff |
| `AUTO_HANDOFF_POST_TERMINATE` | `1` | 设为 `0` 关闭 `PostInvocation` 自动终止（调试用） |
| `CONTEXT_GUARD_MODE` | `passive` | `passive`（默认只追踪不拦截）/ `warn` / `block` / `off` |
| `CONTEXT_GUARD_IDLE_SEC` | 按策略 | 覆盖所有模型族的拦截空闲秒数阈值 |
| `CONTEXT_GUARD_MIN_TOKENS` | 按策略 | 覆盖触发自动交接/拦截的最小上下文 Token 数 |
| `PYTHON_BIN` | `/usr/bin/python3` | Sidecar 调用 Python 的路径覆盖 |

运行 `python3 -B ~/.agents/hooks/update-cache-ttl.py --days 30` 可按本机近期历史自动校准各模型族的缓存衰减阈值，同时完整保留你的 `auto_handoff` 与 `user_overrides` 配置。

---

## 目录结构

```text
.
├── install.sh                         # 一键安装脚本（支持 --link 软链模式）
├── uninstall.sh                       # 安全卸载脚本
├── plugin/                            # Antigravity 插件本体 -> ~/.gemini/config/plugins/context-handoff/
│   ├── plugin.json
│   ├── mcp_config.json
│   ├── bin/server.py                  # MCP Server + App-only 工具后端
│   ├── sidecars/handoff_panel/
│   │   ├── main.mjs                   # 自适应热缓存定时器 + relay.sock 桥接
│   │   ├── package.json
│   │   └── sidecar.json
│   └── ui/
│       ├── card.html                  # 预构建单文件 MCP App（开箱即用）
│       ├── package.json               # 二次开发依赖声明
│       ├── build.mjs                  # 重建 card.html 的 esbuild 脚本
│       └── src/app.ts                 # 卡片前端 TypeScript 源码
├── hooks/                             # 跨端 Hooks -> ~/.agents/hooks/
│   ├── context-guard.py               # 统一守卫与自动 Handoff 生命周期状态机
│   ├── auto-handoff.py                # 增量无 LLM 交接单生成器（非 Desktop 端）
│   ├── update-cache-ttl.py            # 基于本地历史校准各模型族缓存 TTL
│   └── cache_ttl_policy.default.json  # 默认官方基线策略模板
└── skills/
    └── handoff/
        └── SKILL.md                   # 手动 /handoff 5 段式交接规范 Skill
```

### 修改卡片 UI（二次开发）

普通安装**不需要**执行此步骤；仅当你修改了 `plugin/ui/src/app.ts` 或卡片样式时才需要重新生成 `card.html`：

```bash
cd plugin/ui
npm install
npm run build
```

若要手动重启运行中的 `handoff_panel` Sidecar（注意不要用 `pkill -f main.mjs`，避免误伤其他插件 Sidecar）：

```bash
PID=$(lsof -t ~/.gemini/antigravity/sidecar_data/context-handoff/handoff_panel/relay.sock | head -n 1)
[ -n "$PID" ] && kill "$PID"
```

---

## License

[MIT](LICENSE)
