# Billion Context Studio

> 面向 **Google Antigravity** 的原生上下文压缩、KV-Cache 按模型自适应保活、崩溃抢救与极速批处理加速插件（**v3.4.0**）

![Version](https://img.shields.io/badge/version-v3.4.0-5e6ad2)
![Python](https://img.shields.io/badge/Python-3.12%2B%20Stdlib-34c77b)
![Deps](https://img.shields.io/badge/dependencies-zero-34c77b)
![License](https://img.shields.io/badge/license-MIT-8a8f98)

**纯 Python 3.12 标准库实现（零外部 `pip` / `npm` 依赖）**，通过原生 **MCP Server + 5 阶段 Lifecycle Hooks + Sidecar Web UI** 深度集成进 Google Antigravity，解决长对话上下文爆窗、大文件与终端日志刷屏浪费 Token、KV 缓存频繁冷启动、`/compact` 后记忆丢失及会话卡死问题。

---

## 核心特性

### 1. Linear 工程风原生控制台 · 自动跟随会话与主题
- **无缝会话自动跟随**：基于 Antigravity 原生 Sidecar Web UI，切换任意历史对话或点击 `+ 新建对话` 时自动切换/重置，每 **1.5 秒**实时同步，无需手动选会话或手动刷新。
- **自动跟随深浅主题**：基于 [`DESIGN.md`](DESIGN.md)（参照 `VoltAgent/awesome-design-md/linear`）打造，实时监听宿主 `--background` 与系统 `prefers-color-scheme`，深色 / 浅色模式零闪烁毫秒级切换。
- **一目了然「上下文窗口」卡片**：严格按最新 API 实测 `input_tokens + cache_read_tokens` 与 `/compact` 边界精准统计，自动识别模型容量（`128K / 200K / 256K / 512K / 1M`），直观展示占比、剩余空间、分段进度条（含 88% 警戒线）、缓存前缀、本轮新增与 `tok/s`。

### 2. 多引擎无损上下文压缩（零 LLM 消耗 + 3 级 LSM 记忆树）
- **零 LLM 抽取式折叠与蒸馏**：控制台一键或通过 `compress(operation='auto_fold' | 'auto_distill')` 在 `<20ms` 内、**消耗 0 Token** 完成历史步骤折叠与 T1→T2 蒸馏，内置观测掩码与 3 级收敛保证。
- **3 级 LSM 分级存储 & 无损还原**：支持 `T1 片段 → T2 里程碑 → T3 纪元` 持久化至本地 SQLite WAL + FTS5，硬保护近期工作尾；随时可用 `search_context` 跨会话检索或 `decompress` 还原原文。
- **活体状态锚点 & `/compact` 自动回注**：续接点（`acp_handoff.md`）与 `/compact` 后自动回注 `<acp-memory-rehydration>` 自动携带 Pinned 约束、LSM 记忆块、已修改文件列表与最近测试结果，压缩或换新会话不丢进度。

### 3. 按模型自适应 KV-Cache 监测与自动续温
- **按模型预设 + 跨会话实测学习**：内置模型缓存 TTL 预设（如 Neon `60 分钟`、Flash `8 分钟`），并在 `5m / 8m / 15m / 30m / 60m` 梯度间基于真实缓存命中与空闲失效间隔**双向自动校准**，跨会话持久化复用。
- **智能动态保活（Auto-Keepalive）**：实时追踪 15 轮缓存命中趋势、TTL 倒计时与缓存失效归因；提供 `关闭 / 自适应 / 4m / 9m / 15m / 55m` 档位，「自适应」模式在缓存临近过期前（最后 8%）自动轻量保活。

### 4. 全链路源头控膨护栏
- **Python AST 代码骨架 & 4 档读限额**：模型盲读超大文件时首读返回精准 AST 函数签名、类型注解与行号区间（二连读放行）；图片、PDF、音视频等二进制文件自动直通。
- **命令语义级 CLI 降噪（`≤ 8.8 KB`）**：针对 `git diff`、`git status`、`pytest / unittest / vitest / cargo / go test` 及常见 Linter 输出做结构化压缩，折叠刷屏日志、**0% 丢弃报错堆栈**，全量日志归档至本地 FTS5 知识库。
- **会话级 SHA-256 去重与增量 Diff**：同会话重复命令输出自动压成 ~15 Token `§ref` 引用；重复读未改大文件自动提醒；支持可选 `diff_read` 增量差异守卫；自动拦截 `.env` / 私钥直读并对日志密钥脱敏。

### 5. Watchdog 看门狗 & 一键崩溃抢救
- 后台 Sidecar 每 20 秒检测多会话心跳与修改文件，异常卡死时自动生成脱敏抢救简报 `acp_rescue.md`，支持一键复制粘贴到新对话原地接盘。

### 6. `agy-fast` 级极速批处理与原子多文件编辑引擎（v3.4.0 新增）
- **原子/尽力而为多文件编辑 `apply_edits`**：单轮最多编辑或创建 **50 个文件**，支持工作区边界与 `.git`/敏感文件防护、全局唯一 `<=50` 行漂移自动恢复、保留 CRLF/UTF-8 BOM、缩进/Tab 错配诊断、可选紧凑 Diff 及内联 `verify` 命令校验；编辑后**自动刷新 ACP 读去重缓存并写入崩溃抢救已修改文件账本**。
- **15+ 语言符号大纲 `quick_outline`**：单轮最多扫描 **40 个文件**（Python AST + TS/JS/Vue/HTML/CSS/Go/Rust/Java/Kotlin/C#/C++/GDScript/Shell/Markdown/JSON/YAML），广度优先水位预算严格 `<= 8.8 KB`。
- **并发 `batch_search`（20 路） & `run_checks`（12 路）**：`batch_search` 支持 `text` / `regex` / `glob`（含 `mtime` 排序）/ `fuzzy` 模糊路径 / 只读白名单 `git` 查询，优先调用本地 `rg` 并无缝回退纯 Python；`run_checks` 共享 `150s` 全局预算、支持 Windows PowerShell 拆壳、UTF-8/GBK 混合防乱码、超时强杀进程树与 Head-Tail 折叠。
- **250ms 熔断 `SessionStart` 快照**：自动注入 2 级目录树、git 分支、npm 脚本与 `>24KB` 超大规则文件截断预警。

---

## 快速安装

### 环境要求
- **Python 3.12+**（零外部依赖）
- **Node.js 18+**（用于运行 Antigravity 原生 Sidecar Web UI）
- **Google Antigravity**（Windows / macOS / Linux）

### 方式一：源码一键安装（推荐）

```powershell
# 1. 克隆仓库或解压源码发布包
git clone https://github.com/zhengwuji/Antigravity-IDE-youhua.git
cd Antigravity-IDE-youhua

# 2. 一键安装到 ~/.gemini/config/plugins/billion-context 并热重载 MCP
python bili.py install
# Windows 也可以直接运行：
.\bili.cmd install
```

### 方式二：Release 插件包解压安装

1. 从 [Releases](../../releases) 下载 `billion-context-plugin-v3.4.0.zip`。
2. 解压至 Antigravity 插件目录（确保目录内直接包含 `plugin.json`）：
   - **Windows**：`C:\Users\<你的用户名>\.gemini\config\plugins\billion-context\`
   - **macOS / Linux**：`~/.gemini/config/plugins/billion-context/`
3. 重启一次 Antigravity 即可启用右侧 **Billion Context 控制台** 与全部工具。

### 卸载

```powershell
python bili.py uninstall
```

---

## 使用指南

### 1. 右侧原生控制台
在 Antigravity 侧边栏打开 **「Billion Context 控制台」**：
- **顶部卡片**：实时查看当前会话的上下文窗口占用、剩余额度、缓存命中率、生成速度（`tok/s`）与累计节省 Token。
- **一键操作**：点击 **「生成续接点」** 生成 `acp_handoff.md`；点击 **「折叠」/「蒸馏」** 零耗归档历史步骤；点击右上角 **「抢救」** 生成并复制脱敏抢救简报。
- **4 大功能视图**（通过下拉菜单切换）：`概览与自动续温` · `看门狗与崩溃抢救` · `记忆树与知识库` · `配额护栏与设置`。

### 2. 续接点怎么用
- **开新对话无缝接力**：点击 `+ 新建对话`（同一工作区），发送：
  > 请先读取 `<会话目录>/acp_handoff.md`（或用 `search_context(workspace_wide=True)` 恢复上个会话记忆），然后继续做：……
- **当前对话压缩续写**：生成续接点后直接发 `/compact`，下一轮插件 Hook 会自动回注 Pins、LSM 记忆块与活跃文件状态。

### 3. 核心 MCP 工具速查

| 工具 | 作用 |
| :--- | :--- |
| `acp_status` | 查看当前窗口占用、KV-Cache 状态、节省账本与可折叠区间 |
| `compress` | `capture` / 零耗 `auto_fold` 折叠为 T1；`distill` / `auto_distill` / `condense` 升 T2/T3 |
| `decompress` | 按 `block_id` 或 `range_ref` 跨会话无损还原原始转录或子块摘要 |
| `search_context` | 跨会话统一检索 Pins、LSM 记忆块、FTS5 知识库与历史转录 |
| `pin_context` | 固定/更新/取消项目级或会话级关键约束（压缩与跨会话永久保留） |
| `handoff_checkpoint` | 生成或读取无损续接点 `acp_handoff.md` |
| `apply_edits` | 单轮原子/bestEffort 批量修改多文件（最多 50 文件），支持漂移自愈、紧凑 Diff、内联 `verify` 并自动同步 ACP 缓存与抢救账本 |
| `quick_outline` | 单轮提取最多 40 个文件的 15+ 语言符号与行区间大纲（Python AST + 多语言大括号/标签/标题追踪，`≤ 8.8 KB`） |
| `batch_search` / `read_slices` / `run_checks` | 20 路并发 `rg`/模糊/只读 `git` 检索、大纲+`lineRanges` 切片、12 路并发检查与 Head-Tail 折叠（`≤ 8.8 KB`） |
| `ctx_index` / `ctx_execute` / `ctx_rescue` / `ctx_purge` | 大文档 FTS5 建索引、本地沙盒分析大日志、生成抢救简报、清理缓存 |

### 4. 命令行工具 (`python bili.py` / `.\bili.cmd`)

| 命令 | 说明 |
| :--- | :--- |
| `python bili.py install` | 同步安装插件并自动清理旧版本残留文件、热重载 MCP |
| `python bili.py pack` | 按 `plugin.json` 版本号自动打包插件包、源码包与 `SHA256SUMS.txt` |
| `python bili.py status` | 查看当前会话窗口占用、KV 缓存、节省统计与 LSM 记忆树 |
| `python bili.py doctor` | 诊断安装状态、SQLite FTS5、Watchdog 心跳与 `agentapi` 健康度 |
| `python bili.py audit` | 体检 MCP Turn-0 前缀开销与本地 Skills Frontmatter 开销 |
| `python bili.py mode <preset>` | 切换读文件护栏：`host-45k` / `fast-32k` / `balanced-16k` / `strict-8k` / `off` |
| `python bili.py keepalive <mode>` | 切换自动续温：`off` / `auto` / `4m` / `9m` / `15m` / `55m` |
| `python bili.py rescue` | 输出当前会话的脱敏崩溃抢救简报 |
| `python bili.py widget` | 启动 Windows 底部输入栏固定按钮小组件（可双击 `start_widget.bat`） |

---

## 项目结构

```text
├── DESIGN.md                        # Linear 极简工程风 UI 设计规范
├── CHANGELOG.md                     # 版本更新日志
├── bili.py / bili.cmd               # CLI 工具（install / pack / status / doctor / audit）
├── install.py                       # 插件同步安装器
├── tests/test_acp.py                # 完整单元与端到端集成测试套件
└── plugin/
    ├── plugin.json                  # 插件清单与单一版本源
    ├── mcp_config.json              # MCP Server 配置
    ├── hooks.json                   # 5 阶段 Lifecycle Hooks 挂载配置
    ├── core/
    │   ├── acp_store.py             # SQLite WAL + FTS5 3 级 LSM 记忆内核与精准窗口统计
    │   ├── fast_tools.py            # 极速批处理引擎（apply_edits / quick_outline / 20x batch_search / 12x run_checks / 250ms 快照）
    │   ├── guard_engine.py          # KV-Cache 按模型自适应学习、配额护栏、Watchdog 与批处理联动
    │   └── smart_compressor.py      # Python AST 骨架、命令语义 CLI 压缩与零耗抽取折叠引擎
    ├── server/mcp_server.py         # 纯标准库 JSON-RPC 2.0 MCP Stdio 服务
    ├── scripts/
    │   ├── hook_runner.py           # 5 阶段 Hook 调度器（0-byte stderr & Fail-Open）
    │   ├── cli_filter.py            # 透明 CLI 降噪与 SHA-256 去重归档器
    │   └── chatbar_widget.py        # Windows DWM 硬件圆角 + SDF 抗锯齿输入栏小组件
    ├── sidecars/watchdog/           # 原生 Sidecar Web UI（自动跟会话）+ 后台 Watchdog 守护
    └── ui/dashboard.html            # Linear 风格深浅双主题控制台页面
```

## 运行测试

```powershell
python -m unittest discover -s tests -v
```

---

## 致谢与协议

- 融合并借鉴了 [`INK-Q/agy-fast`](https://github.com/INK-Q/agy-fast)、[`YukinoWei/Antigravity-billion-context`](https://github.com/YukinoWei/Antigravity-billion-context)、[`ranxianglei/billion-context`](https://github.com/ranxianglei/billion-context)、[`zou172866/Antigravity-agy-dart`](https://github.com/zou172866/Antigravity-agy-dart)、[`headroomlabs-ai/headroom`](https://github.com/headroomlabs-ai/headroom)、[`rtk-ai/rtk`](https://github.com/rtk-ai/rtk)、[`ojuschugh1/sqz`](https://github.com/ojuschugh1/sqz)、[`Martian-Engineering/lossless-claw`](https://github.com/Martian-Engineering/lossless-claw) 与 [`VoltAgent/awesome-design-md`](https://github.com/VoltAgent/awesome-design-md) 的优秀设计理念。
- 采用 [MIT License](LICENSE) 开源。
