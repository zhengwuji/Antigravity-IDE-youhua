# 更新日志 (Changelog)

## v3.4.0 (2026-12-08)

- **深度融合 `agy-fast` 核心加速能力（纯 Python 3.12 零依赖原生实现，零冲突整合）**：
  - **新增 `apply_edits` 原子多文件批量编辑 + 内联校验工具**：单轮最多支持 50 个文件（`hunks` 替换或 `create` 新建），提供工作区路径边界与 `.git`/敏感文件防护、全原子提交与 `bestEffort` 模式、全局唯一 `<=50` 行漂移自动恢复、保留原文件 CRLF/UTF-8 BOM、缩进/Tab 错配诊断、可选紧凑 Diff 及内联 `verify` 命令；落盘后**自动触发 ACP 读去重缓存失效与 Watchdog `modified_files` / `last_test_status` 同步**，彻底消除多工具协作盲区。
  - **新增 `quick_outline` 15+ 语言符号大纲工具**：单轮最多提取 40 个文件的 `[startLine-endLine]` 符号/结构地图（Python AST 骨架 + TS/JS/Vue/HTML/CSS/Go/Rust/Java/Kotlin/C#/C++/GDScript/Shell/Markdown/JSON/YAML），配合广度优先水位字节预算严格控制在 `≤ 8.8 KB`；`read_slices` 同步支持 `lineRanges` 紧凑语法（如 `"src/app.py:10-30,50-80"`）。
  - **全面升级 `batch_search`（20 路并发）**：支持 `text` / `regex` / `glob`（含 `sortBy="mtime"`）/ `fuzzy` 模糊路径打分 / 严格只读白名单 `git` 查询，优先调用本地 `rg`（ripgrep）并在缺失时无缝回退纯 Python，自动修复 `a|b` glob 写法并按水位预算公平分配输出。
  - **全面升级 `run_checks`（12 路并发）**：支持 `concurrency`（1–8）、共享 `150s` 调用预算防 MCP 超时、`outputMode="compact"|"full"`、Windows 简单 PowerShell 包装自动拆壳、UTF-8/GBK 混合防乱码解码、超时强杀进程树以及 Head-Tail 错误折叠。
  - **升级 `SessionStart` 250ms 熔断快照与 `rules/AGENTS.md`**：自动注入 2 级目录树、git 当前分支、npm 脚本、`>24KB` 超大规则文件截断预警，以及 `>150k` 长会话图片隔离建议；`bili outline` 支持多文件、`bili doctor` 新增 `ripgrep` 探测。
  - **修复 Windows PowerShell 下 `PreToolUse` `cli_filter.py` 改写报 `ParserError` 的问题**：改用 PowerShell 合法调用符 `& '...'` 与 `--cmd-b64` UTF-8 Base64 传参，彻底解决含中文/空格/双引号命令（如 `python -m unittest discover -s "..."`）被 Hook 改写后解析崩溃及中文乱码问题。

---

## v3.3.2 (2026-12-04)

- **彻底修复 `chatbar_widget.py` 高 CPU 与拖累 `dwm.exe` 问题**：
  - **O(1) 前台窗口快速路径与 PID 缓存**：将 Win32 `ctypes` 函数签名提升至模块级一次性初始化，增加 30s TTL 的 PID→进程名缓存，平时仅通过 `GetForegroundWindow()` 检测前台窗口，彻底消除每 140ms 遍历全系统 `EnumWindows` + 反复 `OpenProcess` 的高开销；同时修复进程名匹配仅认 `antigravity.exe` 导致漏掉 `Antigravity IDE.exe` 的问题。
  - **隐藏态暂停轮询 + 增量签名检测**：当 Antigravity 不在前台（按钮隐藏）时自动暂停 `fetch_snapshot()` 与重绘，并将停靠检测降频至 600ms；切回前台时立即刷新；采用 `brain/` 目录 `mtime` 缓存（10s 间隔）+ SQLite/transcript 文件签名比对，避免每 2.2s 全量扫描全部历史会话目录与无意义 `detail="full"` 重算。
  - **SDF 渲染脏检查与 LRU 缓存**：为 `render_aa_button_ppm` / `render_aa_progress_bar_ppm` 添加 `@functools.lru_cache(maxsize=64)`，并对按钮、进度条、缓存胶囊添加状态键脏检查，状态未变化时零计算、零重建 `PhotoImage`、零触发 DWM 合成。
  - **绑定宿主生命周期与心跳节流**：新增每 10s 一次的 `Toolhelp32` 宿主存活检测，连续 30s 无 Antigravity 进程时自动退出清理 PID 文件；将后台心跳周期调整为 30s 且仅在状态变更或间隔 ≥60s 时写入 SQLite。

---

## v3.3.1 (2026-11-30)

- **UI 自动跟随 Antigravity 宿主与系统主题**：实时监听 Antigravity Sidecar `theme-change`（基于 `--background` 亮度精准判定）与操作系统 `prefers-color-scheme`，切换深色/浅色/跟随系统时控制台毫秒级自动切换，彻底修复浅色模式下“白底黑卡片、标题隐身”问题。
- **精修 Linear 浅色主题（Light Mode）**：重新校准浅色模式下的纯白卡片、发丝边框、柔和阴影、高对比语义状态色与原生滚动条 `color-scheme`。

---

## v3.3.0 (2026-11-30)

### 基于 `DESIGN.md`（Linear 极简工程风）全面重做控制台 UI

- **引入工程级设计规范 [DESIGN.md](DESIGN.md)**：参照 `VoltAgent/awesome-design-md/design-md/linear` 完整定义深邃蓝黑阶梯画布（`#08090a` / `#0f1011` / `#121315` / `#191a1b`）、发丝边框（`#23252a` / `#34343a`）、4 级文本亮度阶梯、克制靛蓝强调（`#5e6ad2` / `#7170ff`）与负字距精密排版。
- **全面去 Emoji 化与微矢量图标**：控制台所有按钮、状态胶囊与导航菜单统一升级为 `13px` 极细描边矢量 SVG 图标，视觉密度与专业感大幅提升。
- **重构「上下文窗口」卡片与内嵌数据条**：采用 Linear 标志性 `6px` 精准分段进度条（含 88% 警戒线）与发丝分割 3 列数据条（缓存前缀 / 本轮新增 / 生成速度 `tok/s`），信息层级一眼清晰。
- **升级命令面板风下拉菜单与表单控件**：统一 `4px/6px/8px/10px` 严格圆角体系、内嵌式分段选择器、靛蓝精密开关与明暗双主题完整适配。

---

## v3.2.2 (2026-11-29)

- **修复空白新对话搜索报错**：在 `+ 新建对话` 中直接检索记忆树/Pins/知识库时，不再报 `No active session found`，支持直接跨工作区全局检索。
- **修复 `/compact` 后 CLI 去重残留问题**：`ctx_purge(scope='session'|'stale'|'all')` 同步清理 `cli_dedup_cache` 与 `file_snapshots`，避免压缩后误返回已丢失的旧命令 `§ref` 引用。
- **修复 64 位 Windows 进程句柄截断风险**：为 `acp_store.is_widget_running()` 与 `chatbar_widget.is_pid_alive()` 补齐 `wintypes.HANDLE` 显式类型声明。
- **增强 Sidecar 稳定性与交互**：为 `main.mjs` 桥接调用增加 12s 超时保护防止轮询卡死；空白新会话点击「生成续接点 / 抢救」给出友好中文提示而非 HTTP 500；修复 Watchdog 会话窗口占比优先读取真实模型 `physical_window`。
- **同步桌面小组件与安装器**：小组件补齐 `55m` 续温档位并移除旧“物理轨迹窗口”文案；`install.py` 升级同步时自动清理历史残留旧文件。

---

## v3.2.1 (2026-11-28)

- **KV 缓存按模型自适应保活**：内置按模型缓存 TTL 预设（如 Neon 60 分钟、Flash 8 分钟，其余模型 5 分钟起步），并在 `5m / 8m / 15m / 30m / 60m` 梯度间基于真实缓存命中与空闲失效间隔双向自动校准、跨会话持久化。
- **智能动态保活窗口**：自适应模式按当前模型有效 TTL 的最后 8%（`65s–180s` 提前量）精准续温；控制台自动续温区新增实时 TTL 来源标签与 `55 分钟` 手动档位。

---

## v3.2.0 (2026-11-27)

### 上下文压缩引擎升级

- **零 LLM 抽取式折叠与蒸馏**：新增 `compress(operation='auto_fold' | 'auto_distill')` 与控制台一键零耗折叠，内置观测掩码与 3 级收敛保证，`<20ms` 完成历史轮次压缩且不消耗模型 Token。
- **命令语义级 CLI 压缩**：针对 `git diff`、`git status`、`pytest/unittest/vitest/cargo/go test` 及常见 Linter 输出做结构化降噪，保留 100% 报错堆栈与变更行。
- **会话级 SHA-256 去重与日志模板折叠**：同会话重复命令输出自动替换为极简 `§ref` 引用，连续相似日志自动合并。
- **Python AST 代码骨架压缩**：大文件首读返回精准函数签名、类型注解与行号区间；图片、PDF、音视频等二进制文件自动直通放行。
- **续接点与 `/compact` 自动回注升级**：自动携带当前修改文件列表与最近测试结果，跨会话与压缩后不丢进度。

### 控制台与统计修复

- **重设计「上下文窗口」卡片**：取消“水位”与“物理”冗余说明，直接展示实测占比、已用/总容量、剩余空间、分段进度条（含 88% 警戒线）及缓存/新增/`tok/s`。
- **修复 `/compact` 压缩边界统计偏差**：严格以最新 `CHECKPOINT` 作为活跃窗口分界，按 API 实测 `input_tokens + cache_read_tokens` 精准计数，同步修正上下文构成与缓存失效归因字段。
- **无缝会话自动跟随**：通过原生 Sidecar Web UI 自动识别当前对话与 `+ 新建对话`，切对话瞬间同步，无需手动切换。

---

## v3.0.0 (2026-11-26)

### 首个正式发布版本

- **3 级 LSM 无损记忆树**：支持 `capture` (T1) → `distill` (T2) → `condense` (T3) 分层折叠、受保护近期工作尾、跨会话 FTS5 检索与 `decompress` 原文无损还原。
- **KV-Cache 监测与自动续温**：实时计算缓存命中率、15 轮趋势、TTL 倒计时与失效归因，支持 Auto-Keepalive 自动保活。
- **配额护栏与防噪工具链**：4 档大文件读限额、重复读去重、`diff_read` 增量守卫、敏感文件/密钥脱敏、`<=8.8KB` 终端降噪，以及 `batch_search` / `read_slices` / `run_checks` / `ctx_index` / `ctx_execute`。
- **动态模型窗口与崩溃抢救**：自动适配 `128K / 200K / 256K / 512K / 1M` 模型窗口，内置看门狗心跳、一键抢救简报与无损续接点。
- **原生控制台与固定输入栏按钮**：原创深色 Bento 控制台（1.5s 实时同步、无横向滚动条）与 Antigravity 专属桌面小组件。
