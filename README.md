<div align="center">

# Billion Context Studio

**面向 Google Antigravity 的全链路上下文工程、自适应缓存保活、高速本地批处理与崩溃抢救插件**

![Version](https://img.shields.io/badge/version-V1-5e6ad2?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.12%2B%20Stdlib-34c77b?style=flat-square)
![Dependencies](https://img.shields.io/badge/dependencies-zero-34c77b?style=flat-square)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-56b6f6?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-8a8f98?style=flat-square)

[核心特性](#核心特性) · [快速安装](#快速安装) · [使用指南](#使用指南) · [MCP 工具速查](#核心-mcp-工具速查) · [命令行工具](#命令行工具) · [更新日志](CHANGELOG.md)

</div>

---

**纯 Python 3.12 标准库实现（零外部 `pip` / `npm` 依赖，单 MCP 进程运行）**，通过原生 **MCP Server + 5 阶段 Lifecycle Hooks + Sidecar Web UI** 深度集成进 Google Antigravity。

它直击长周期 AI 编程的 5 大痛点：

| 常见痛点 | Billion Context Studio V1 解决方案 |
| :--- | :--- |
| 长对话越写越慢、上下文突然爆窗 | **极致自动压缩闭环（Auto + Manual）**：前端 18 语言骨架强控（`12KB` + 突发读流控 + `2.4KB` CLI 上限）+ 后台 `<20ms / 0 Token` 自动 `T1→T2→T3` LSM 折叠 + **空闲超阈值自动真 `/compact` 清窗** + 一键手动压缩自动生成续接点并发送 `/compact` |
| 感觉和正常 `/compact` 没区别，压缩后丢架构与细节 | 抗 EOF 重试的 `CHECKPOINT` 精准检测 + 6,000 字符高保真 `<acp-memory-rehydration>` 自动无损回注（Pins + 真实决策 + 修改账本 + LSM 树 + FTS5 知识库）+ 随时 `decompress` 还原原文 |
| 读大文件、刷屏测试日志狂烧 Token | 通用 Base64 CLI 透明降噪（`≤6KB` / 高压 `3.6KB`，0% 丢堆栈）、压力自适应 AST 骨架、切片级重复读去重 + `agy-fast` 超限私有 `spills/` 溢写与失败源码自动回填 |
| Orchestrator（`4n` 审查 + `4h` 执行）或长思考导致误保活/冷启动 | 分模型族独立 KV 追踪 + 自动识别 Orchestrator 模式，默认按主模型（`4n` 60m）保活不误按 `4h`（5m）狂发；自动屏蔽子代理误保活 |
| 多文件重构、批量检索、大文件探索来回回合过多 | **100% 完整移植 `INK-Q/agy-fast v0.3.5`**：`quick_outline`（18+ 语言 + `skeleton`）、7 模 `batch_search`（含 `symbol`/`related`/`enclosing`/16 只读 git）、`read_slices`（`symbols` 符号体 + `lineRanges` + PageRank `repo_map`）、50 文件原子/`bestEffort` WAL `apply_edits`、12 路 `failFast` `run_checks` 与 `--cli` 模式 |

---

## V1 任务与记忆

- **自动新建会话**　默认开启。正常结束一轮且达到动态压缩阈值时，若最新回复以独立的 `- [~] 任务` 行结束，插件通过宿主 agentapi 在当前项目请求新会话。只接力明确进行中的授权工作，待办建议、等待确认、报错或中止不触发。每次人工输入最多自动接力一次，同项目冷却 10 分钟。新会话须在 2 分钟内通过项目、来源和交接包校验。启动失败或宿主不支持时保留原会话和原有压缩机制。模型调用可能消耗额度。设置中可关闭“自动新建会话”。

在控制台顶部展开 **任务与记忆**。新版本不需要额外的模型密钥。已有显式设置优先于默认值。

- **续接任务**　使用 `- [ ]`、`- [~]`、`- [x]` 标注待办、进行中和已完成。面板跟踪最近 16 项，同名任务按最新状态更新。每轮正常结束后自动保存通过校验的脱敏交接包（可通过 auto_handoff 关闭），在同一项目的新会话输入“继续上次任务”。最近一份本地交接包有效期为 24 小时，也可检查后手动复制。Git 对比仅检查已跟踪文件的状态，不比较文件内容。
- **压缩检查**　检查最终文本中的最新指令和关键规则。预算不足会精简重试，仍不完整时阻止插件发送压缩指令。IDE 自身发起的压缩不受此限制。面板同时显示各类信息的完整保留数量。
- **七种策略**　自动、编程、调试、研究、规划、省钱、保真按会话保存。自动模式依据最新指令选择优先顺序。当前压缩周期至少有 3 次正增长后，用最近最多 8 个轮次差值的正值中位数预测余量，触发阈值最多提前 10 个百分点。
- **减少重复**　小文件的完整差异不超过 140 行、6000 字节且小于文件的 65% 时优先展示差异，重复请求可强制整读。重复命令、报错和交替操作仅提示。排行根据最近 200 次工具事件估算，重复参数可能包含合理重试，金额按配置费率估算。
- **项目记忆**　笔记来自工作区 Pin，可单独停用。经验按工作区检索，180 天前的经验不自动推荐。可停用或恢复单条推荐。转向指令会标记旧目标，原文仍保留。
- **维护**　面板可比较最近 50 个检查点，并检查数据库、近期异常和编辑后的测试记录。每日巡检清理 7 天前的读取与命令缓存，分批压缩超过 30 天的事件与检查点元数据。保留原始归档和用户文件。查看诊断时，旧版检查点缺失的字段显示为缺少快照。

## 核心特性

### 1. Linear 工程风原生控制台 · 自动跟随会话与主题
- **无缝会话自动跟随**：基于 Antigravity 原生 Sidecar Web UI，切换任意历史对话或点击 `+ 新建对话` 时自动切换/重置，每 **1.5 秒**实时同步，无需手动选会话或手动刷新。
- **零闪烁深浅双主题**：严格遵循 [`DESIGN.md`](DESIGN.md)（Linear 极简工程风），实时监听宿主 `--background` 与系统 `prefers-color-scheme`，深色 / 浅色模式毫秒级自动切换。
- **一目了然「上下文窗口」卡片**：严格按最新 API 实测 `input_tokens + cache_read_tokens` 与 `/compact` 边界精准统计，自动适配 `128K / 200K / 256K / 512K / 1M` 模型容量，展示占比、剩余空间、分段进度条（含 88% 警戒线）、缓存前缀、本轮新增与 `tok/s`。

### 2. 极致自动压缩闭环 + 手动双模式无损压缩（v4.0，超越原生 `/compact`）
- **18 语言源头骨架强控 & 突发读流控（进入物理窗口前砍掉 75%–90% 体积）**：`PreToolUse` 大文件拦截全面升级为 `agy_outliners` 18+ 语言签名骨架引擎（支持 TS/JS/Vue/Python/Go/Rust/Java/C++/SQL/Dockerfile/Terraform 等，首读出骨架、二连读放行）；开启 **极致模式（`extreme-12k`）** 后，单文件收紧至 `12 KB`、120 秒内连读 `≥3` 个中等文件自动触发突发读骨架流控，同时 `cli_filter.py --cmd-b64` 内联命令输出收紧至 **`2.4 KB`**（常规 `6 KB` / 高压 `3.6 KB`，原文全量入 FTS5 知识库）。
- **空闲超阈值自动真 `/compact` 清窗（6 重防误触安全护栏）**：Watchdog Sidecar 在全自动 `T1→T2→T3` 零耗折叠与 `acp_handoff.md` 续接点封存完成后，可在**零活跃任务 + 当前最新主标签页空闲 20s..900s + 非子代理 + 前台窗口确认为 Antigravity + 10 分钟防循环冷却**的前提下自动向输入框发送 `/compact` 释放真实物理窗口；切到其他应用时静默跳过且不消耗冷却。
- **100% 抗重试无损回注（`/compact` 后立即可见差异）**：基于 `transcript.jsonl` 真实 `CHECKPOINT` 步骤自检（支持 `<60K` / `100K` 小窗模式，遭遇 API EOF 重试也不丢失），压缩后自动补折遗留步骤并回注 **6,000 字符级 `<acp-memory-rehydration>`**（Pins + 目标/下一步 + 修改账本 + LSM 分层记忆 + FTS5 知识库索引），同步弹出零前缀污染 UI 确认卡；随时可用 `decompress` 无损还原压缩前任意原文。
- **保留并升级一键手动压缩闭环**：控制台点击 **「手动压缩」** 自动完成全量零耗 `T1→T2→T3` 折叠、**保底生成最新续接点 (`acp_handoff.md`)** 并**自动发送 `/compact` 指令**（无需再手动输入 `/compact`）；同时保留独立的「生成续接点」「折叠」「蒸馏」与 MCP `compress` / `python bili.py compress`。

### 3. Orchestrator 感知的分模型自适应 KV-Cache 监测与自动续温
- **Orchestrator 多模型精准保活（`4n` 审查 + `4h` 执行）**：为每个模型族独立追踪缓存时间与命中率，自动识别同会话混用的 Planner 主模型（如 `Gemini 4 Neon` 60m）与 Executor 执行模型（如 `Gemini 4 Hydrogen` 5m）；**默认按主模型 (`4n`) 节拍保活**，不再误按 `4h`（5m）高频触发，并可在控制台按需切换「主模型优先 / 最短 TTL」。
- **抗污染双向 TTL 学习 + 子代理防误保活**：统一归一化 `-xhigh / -tiered` 等变体后缀，严格过滤 `<300s`、重启与前缀变动伪冷启动样本；自动跳过无 `USER_INPUT` 的后台子代理会话，杜绝给已结束子代理发 `OK`。

### 4. 完整移植 `INK-Q/agy-fast v0.3.5` 全部能力 + PageRank 仓库地图 & WAL 撤销（v3.9）
- **18+ 语言符号大纲与 `skeleton` 签名骨架 (`quick_outline` / `read_slices`)**：完整支持 TS/JS（含 Express/Fastify 路由与测试块）、Vue/Svelte SFC、Astro、HTML/CSS、Python（含路由/`@dataclass`/`@pytest.fixture`）、GDScript、Go、Rust、Java/Kotlin/C#/Swift/C++/Dart、Shell、Markdown、JSON/YAML、SQL、Dockerfile、Protobuf、GraphQL、Terraform；支持 `mode="skeleton"`、`symbols` 符号体直读（`"path::Cls.method"`）、`lineRanges`、UTF-16/GB18030 只读兼容与 PageRank `repo_map`。
- **7 模并发检索 (`batch_search`)**：单轮 20 路并发，支持 `text / regex / symbol（定义优先分桶） / related（Imports+被引用+测试+Git共变） / glob（sortBy=mtime） / fuzzy / 16 条加固只读 git`，支持 `enclosing: true` 展开最内层函数/类、`multiline`、`fileType`、默认排除 lockfile/`*.min.*`/`*.map`、`rg` 加速与超限 `spills/` + FTS5 双归档。
- **原子 & `bestEffort` 跨文件编辑 + WAL 一键撤销 (`apply_edits` / `bili.py undo`)**：单回合跨最多 **50 文件**，支持 `create`/`overwrite`、`startLine`/`endLine`（唯一匹配偏移 `≤50` 行自动纠偏）、`diff: true`（`±2` 行差异）、JSON 字符串兼容、`→` 缩进诊断、`.git`/软链边界防护、内联 `verify`（`CI=1` + 错误源码自动回填 + 溢写）以及 SQLite WAL `rollback_id` 原子撤销。
- **12 路并发检查与 Swarm `--cli` 直调 (`run_checks` / `--cli`)**：支持 `concurrency`（1..8）、共享 150s 预算、`failFast`、`CI=1`、Windows 冗余 PowerShell 透明解包、1 行通过摘要 + 失败源码自动回填 + 信号/NTSTATUS 崩溃诊断；支持 `mcp_server.py --cli` / `bili.py cli`、`bili.py swarm-brief`、`bili.py mcp-config`、流式 `bili.py benchmark` 与 `SessionStart` 24KB 规则超限预警。

### 5. 全链路源头控膨护栏
- **18+ 语言骨架 & 4 档读限额**：盲读超大文件首读返回 `agy_outliners` 18+ 语言签名骨架与行号区间（二连读自动放行）；支持 `>150k` 高水位读图非阻塞 UI 提醒，以及从「本轮膨胀 Top 5」一键加入固定骨架规则。
- **命令语义级 CLI 降噪（`≤ 8.8 KB`）**：针对 `git diff / status`、`pytest / unittest / vitest / cargo / go test` 及常见 Linter 输出做结构化压缩，折叠刷屏日志、**0% 丢弃报错堆栈**，全量日志归档至本地 FTS5 知识库。
- **会话级 SHA-256 去重与安全脱敏**：同会话重复命令输出自动压缩为 ~15 Token `§ref` 引用；支持未改文件重复读去重与默认开启的 `diff_read` 增量差异守卫；拦截 `.env` / 私钥直读并对日志密钥自动脱敏。
- **自动经验沉淀 & WAL 可视化回退**：命令“先报错 → 修复 → `exit 0`”自动提炼 1 行经验卡写入 FTS5；控制台内置「最近批量编辑 (WAL 一键回退)」。

### 6. Watchdog 看门狗、双客户端挂件与一键崩溃抢救
- 后台 Sidecar 采用**常驻 Python JSON-Lines worker**（轮询 <5ms），每 20 秒检测多会话心跳与修改文件，突发卡死或异常中断时一键生成并复制脱敏抢救简报 `acp_rescue.md`。
- 桌面悬浮挂件支持多客户端自动识别与 `--app-data-dir` 显式绑定，双开 Antigravity / Antigravity IDE 时自动跟随前台窗口切换数据源；`python bili.py doctor` 输出多客户端联合体检报告。

---

## 快速安装

### 环境要求
- **Python 3.12+**（纯标准库，零外部依赖）
- **Node.js 18+**（运行 Antigravity 原生 Sidecar Web UI）
- **Google Antigravity**（Windows / macOS / Linux）

### 方式一：源码一键安装（推荐）

```powershell
# 1. 克隆仓库
git clone https://github.com/zhengwuji/Antigravity-IDE-youhua.git
cd Antigravity-IDE-youhua

# 2. 一键同步安装到 ~/.gemini/config/plugins/billion-context 并热重载 MCP
python bili.py install
# Windows 亦可直接运行：
.\bili.cmd install
```

### 方式二：Release 插件包解压安装

1. 前往 [Releases](../../releases) 下载 `billion-context-plugin-v4.2.0.zip`。
2. 解压至 Antigravity 插件目录（确保目录内直接包含 `plugin.json`）：
   - **Windows**：`C:\Users\<你的用户名>\.gemini\config\plugins\billion-context\`
   - **macOS / Linux**：`~/.gemini/config/plugins/billion-context/`
3. 重启一次 Antigravity 即可在侧边栏打开 **Billion Context 控制台** 并启用全部工具。

### 卸载

```powershell
python bili.py uninstall
```

---

## 使用指南

### 1. 原生控制台操作
在 Antigravity 侧边栏打开 **「Billion Context 控制台」**：
- **顶部遥测区**：实时查看当前会话的上下文窗口占用、剩余空间、缓存命中率、`tok/s`、累计节省 Token 与自动压缩模式状态（`极致闭环 / 全自动+清窗 / 全自动压缩 / 自动折叠 / 手动模式`）。
- **一键动作**：点击 **「手动压缩」** 自动执行全量零耗 `T1→T2→T3` 折叠、生成最新续接点并自动向当前对话发送 `/compact` 指令（免手动输入）；亦可按需单独点击 **「生成续接点」**、单区间 **「折叠」/「蒸馏」**，或点击右上角 **「抢救」** 一键复制脱敏崩溃抢救简报。
- **4 大视图切换**（下拉菜单）：`概览与自动续温` · `看门狗与崩溃抢救` · `记忆树与知识库` · `配额护栏与设置`（内置 **「极致自动压缩闭环」一键总开关**、「空闲超阈值自动发送 `/compact`」开关、`75% / 80% / 82% / 88%` 触发阈值、`12KB` 极致读配额与 `自适应 / 100K / 200K / 512K` 目标预算）。

### 2. 自动压缩、`/compact` 与无损换会话
- **开箱即用「极致闭环 + 自适应续温」**：安装后默认即开启 **极致自动压缩闭环**（`12KB` 18 语言骨架强控 + 120s 突发读流控 + `2.4KB` CLI 限流 + `80%` 阈值自适应窗口 + 空闲自动 `/compact` 清窗）以及 **自适应 KV 缓存续温（`keepalive_mode=auto`，主模型优先 `4n`）**；可在控制台「配额护栏与设置」或 `概览与自动续温` 随时按需微调。
- **当前对话一键释放物理窗口**：直接点击控制台 **「手动压缩」** 即可自动生成续接点并自动发送 `/compact` 无损清空物理窗口（或在输入框手动发 `/compact`），下一轮 `PreInvocation` Hook 会自动回注 Pins、LSM 记忆块与活跃修改文件（`<acp-memory-rehydration>`），随时可用 `decompress` 还原任意原文。
- **开新对话无缝接力**：点击 `+ 新建对话`（同一工作区），发送：
  > 请先读取 `<会话目录>/acp_handoff.md`（或用 `search_context(workspace_wide=True)` 恢复上个会话记忆），然后继续做：……

---

## 核心 MCP 工具速查

| 工具 | 核心作用 |
| :--- | :--- |
| `acp_status` | 查看当前窗口占用、KV-Cache 状态、节省账本与可折叠区间 |
| `compress` | `capture` / 零耗 `auto_fold` 折叠为 T1；`distill` / `auto_distill` / `condense` / `auto_condense` 升 T2/T3；`auto_sweep` 一键全量扫描 |
| `decompress` | 按 `block_id` 或 `range_ref` 跨会话无损还原原始转录或子块摘要 |
| `search_context` | 跨会话统一检索 Pins、LSM 记忆块、FTS5 知识库与历史转录 |
| `pin_context` | 固定/更新/取消工作区级或会话级架构不变量（压缩与换会话永久保留） |
| `handoff_checkpoint` | 生成或读取无损续接点 `acp_handoff.md` |
| `quick_outline` | 极简扁平参数提取最多 40 文件 18+ 语言符号大纲或 `mode="skeleton"` 签名骨架（支持 UTF-16/GB18030 只读） |
| `apply_edits` | 单轮跨最多 50 文件原子/`bestEffort` 批量修改或 `create`（偏移 ≤50 行自动纠偏、`diff`、`verify` 错误回填、WAL `rollback_id` 撤销） |
| `batch_search` | 单轮 20 路并发检索（`text / regex / symbol / related / glob / fuzzy / 16 只读 git`、`enclosing`、`multiline`、`rg` 加速 + 溢写入库） |
| `read_slices` | PageRank 仓库地图（`repo_map=True`）、40 文件大纲、`symbols` 符号体直读（`path::Cls.m`）及 `slices`/`lineRanges` 行切片 |
| `run_checks` | 并发执行最多 12 条非交互检查（`concurrency`、`failFast`、`CI=1`、错误源码自动回填、信号/NTSTATUS 诊断、溢写） |
| `ctx_index` / `ctx_execute` | 大文档/URL 建 FTS5 索引；本地沙盒分析数 MB JSON/CSV/日志并返回精炼摘要 |
| `ctx_rescue` / `ctx_purge` | 生成脱敏崩溃抢救简报；清理 FTS5 知识库、去重缓存与文件快照 |
| `context_estimator_ui` | 打开 Billion Context Studio 原生交互式控制台 |

---

## 命令行工具

支持 `python bili.py <命令>` 或 Windows 快捷命令 `.\bili.cmd <命令>`：

| 命令 | 说明 |
| :--- | :--- |
| `python bili.py install` | 同步安装插件、自动清理旧版残留文件并热重载 MCP |
| `python bili.py pack` | 按 `plugin.json` 版本号自动打包插件包、源码包与 `SHA256SUMS.txt` |
| `python bili.py status` | 查看当前会话窗口占用、KV 缓存、节省统计与 LSM 记忆树 |
| `python bili.py compress` | 手动立即执行全量零耗 `T1→T2→T3` LSM 压缩并生成 `acp_handoff.md` 续接点 |
| `python bili.py autocompress extreme\|on\|off\|status` | 一键开启极致闭环（`extreme`）或细粒度配置自动压缩（支持 `--compact-auto`、`--dispatch-compact on\|off`、`--threshold 75\|80\|82\|88`、`--budget auto\|100k\|200k\|512k`） |
| `python bili.py map` | 生成基于 PageRank 依赖图的工作区核心架构地图（支持 `--focus` / `--max-files`） |
| `python bili.py undo [wal_id]` | 一键原子回滚最近一次或指定的 `apply_edits` WAL 批量编辑 |
| `python bili.py cli <search\|outline\|slice\|edit\|check>` | 直接在终端/Swarm Worker 调用 5 大批处理工具（支持 `--json-b64` / `--from-file` / `--stdin`） |
| `python bili.py swarm-brief` | 输出 `<1 KB` 的 Swarm Worker / 子代理 `--cli` 极简指引（支持 `--profile` / `--tools`） |
| `python bili.py mcp-config [--rules]` | 生成跨客户端标准 MCP 配置片段（支持 `--host` / `--tools` / `--schema-compat minimal`） |
| `python bili.py config` | 持久化 `agy-fast` 引擎配置（`--spill on\|off`、`--profile`、`--edits-format`、`--search-engine`、`--reset`） |
| `python bili.py benchmark` | 流式离线分析本地转录（支持 `--recent`/`--since`/`--days`/`--split-usage`/`--before`/`--after`/`--surfaces` 与诊断建议） |
| `python bili.py doctor [--json]` | 诊断安装状态、`rg`、溢写缓存、24KB 规则超限、本地存储体积、SQLite FTS5 与 Watchdog 健康度 |
| `python bili.py audit` | 体检 MCP Turn-0 前缀开销与本地 Skills Frontmatter 开销 |
| `python bili.py mode <preset>` | 切换读文件护栏：`host-45k` / `fast-32k` / `balanced-16k` / `extreme-12k` / `strict-8k` / `off` |
| `python bili.py keepalive <mode>` | 切换自动续温：`off` / `auto` / `4m` / `9m` / `15m` / `55m`（支持 `--orchestrator-target planner\|shortest`） |
| `python bili.py rescue` | 输出当前会话的脱敏崩溃抢救简报 |
| `python bili.py widget` | 启动 Windows 低 CPU DWM 抗锯齿输入栏小组件（也可双击 `start_widget.bat`） |

---

## 项目结构

```text
├── DESIGN.md                        # Linear 极简工程风 UI 设计规范
├── CHANGELOG.md                     # 版本更新日志
├── bili.py / bili.cmd               # CLI 工具（install / pack / status / benchmark / doctor / audit）
├── install.py                       # 插件同步安装器（自动清理旧残留）
├── tests/test_acp.py                # 完整单元与端到端集成测试套件
└── plugin/
    ├── plugin.json                  # 插件清单与单一版本源
    ├── mcp_config.json              # MCP Server 配置
    ├── hooks.json                   # 5 阶段 Lifecycle Hooks 挂载配置
    ├── rules/AGENTS.md              # 内置 Agent 上下文工程与批处理纪律
    ├── core/
    │   ├── acp_store.py             # SQLite WAL + FTS5 3 级 LSM 内核与精准窗口统计
    │   ├── agy_utils.py             # 参数容错、私有 spills/ 溢写、输出过滤、崩溃信号诊断与错误源码回填
    │   ├── agy_compat.py            # 宿主版本兼容矩阵、roots/list 与全绝对路径 cwd 推断、Schema 裁剪
    │   ├── agy_outliners.py         # 18+ 语言符号大纲与 signatures-only skeleton 骨架引擎
    │   ├── agy_fast.py              # 完整 agy-fast v0.3.5 五工具引擎（quick_outline/read_slices/batch_search/apply_edits/run_checks）
    │   ├── agy_snapshot.py          # <50ms SessionStart 工作区快照与 24KB 规则截断预警
    │   ├── agy_cli.py               # Swarm/子代理 --cli 直调器、swarm-brief 与 mcp-config 生成器
    │   ├── agy_benchmark.py         # 流式 JSONL 离线基准分析器与双条件 Actionable Diagnostics
    │   ├── composer_dispatch.py     # 纯标准库 Antigravity 原生输入框 /compact 发送器
    │   ├── guard_engine.py          # 自适应 KV-Cache、配额护栏、Watchdog 与 WAL 调度中心
    │   └── smart_compressor.py      # PageRank Repo-Map、AST 骨架、语义 CLI 压缩与零耗抽取折叠引擎
    ├── server/mcp_server.py         # 纯标准库 JSON-RPC 2.0 MCP Stdio 服务
    ├── scripts/
    │   ├── hook_runner.py           # 5 阶段 Hook 调度器（0-byte stderr & Fail-Open）
    │   ├── cli_filter.py            # 透明 CLI 降噪与 SHA-256 去重归档器（UTF-8/GB18030 防乱码）
    │   └── chatbar_widget.py        # Windows 低 CPU DWM 硬件圆角 + SDF 抗锯齿输入栏小组件
    ├── sidecars/watchdog/           # 原生 Sidecar Web UI（自动跟会话）+ 后台 Watchdog 守护
    └── ui/dashboard.html            # Linear 风格深浅双主题控制台页面
```

## 运行测试

```powershell
python -m unittest discover -s tests -v
```

---

## 致谢与开源协议

- 融合并借鉴了 [`YukinoWei/Antigravity-billion-context`](https://github.com/YukinoWei/Antigravity-billion-context)、[`ranxianglei/billion-context`](https://github.com/ranxianglei/billion-context)、[`zou172866/Antigravity-agy-dart`](https://github.com/zou172866/Antigravity-agy-dart)、[`INK-Q/agy-fast`](https://github.com/INK-Q/agy-fast)、[`BobbyCats/agy-hyper`](https://github.com/BobbyCats/agy-hyper)、[`MCK564/token-context-mcp`](https://github.com/MCK564/token-context-mcp)、[`mksglu/context-mode`](https://github.com/mksglu/context-mode)、[`MStock2025/mcp-context-cleaner`](https://github.com/MStock2025/mcp-context-cleaner)、[`headroomlabs-ai/headroom`](https://github.com/headroomlabs-ai/headroom)、[`rtk-ai/rtk`](https://github.com/rtk-ai/rtk)、[`ojuschugh1/sqz`](https://github.com/ojuschugh1/sqz)、[`Martian-Engineering/lossless-claw`](https://github.com/Martian-Engineering/lossless-claw) 与 [`VoltAgent/awesome-design-md`](https://github.com/VoltAgent/awesome-design-md) 的优秀设计理念。
- 本项目采用 [MIT License](LICENSE) 开源协议，欢迎 Star、Issue 与 PR。
