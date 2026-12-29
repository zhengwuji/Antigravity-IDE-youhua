# 更新日志 (Changelog)

## V1

- 开始整数版本编号。新增高占用时自动新建会话、同项目交接校验与重复启动保护。

## v4.4.1 (2026-12-29)

- 主会话正常结束一轮后自动保存经校验、脱敏的本地交接包。同项目新会话输入“继续上次任务”即可读取最近 24 小时内的交接包。

## v4.4.0 (2026-12-29)

- 统一任务与记忆面板，支持项目笔记、经验停用、任务清单、检查点及 Git 状态对比、工具消耗排行、诊断和清理。
- 从实际恢复包检查最新指令和关键规则，精简重试仍不完整时禁止插件自动发送压缩。保留会话归档，避免跨项目回退。
- 增加七种压缩策略、按增长预测阈值、重复操作告警、工作区续接、过期缓存维护和冷数据压缩。
- 内置 30 个评测场景，成本报告区分估计和计费。大差异回退完整读取。

## v4.3.0 (2026-12-28)

### 全面采纳 6 项核心优化 + 6 项新功能
- **R1 `cli_filter` 最小净收益门槛（`plugin/scripts/cli_filter.py`）**：默认 `--min-saved-bytes 256`；扣除 ~105B 尾注开销后无净收益时直接透传，根治 `2,401B` 输出追加 `saved 1B` 尾注反而净增上下文与冗余写 vault 的问题。
- **R2 版本与文档/工具清单统一（`mcp_server.py`、`context-curator.md`、`SKILL.md`、`AGENTS.md`、`plugin.json`、`package.json`）**：全部统一至 `4.3.0`（移除 `mcp_server.py` `"3.5.0"` fallback），补齐全部 16 个公开 MCP 工具及 `v4.1–v4.3` 能力说明，并新增自动化一致性测试。
- **R3 `install.py` 安全卸载与多客户端检测**：默认 `uninstall()` 仅删除受管插件文件并保留 `data/` 与 `rules/*.local.md`；新增 `--purge`、`--target` 与 `--dry-run`。
- **R4 关键路径异常可观测化（`plugin/core/error_journal.py`）**：新增线程安全有界内存环 + `silent_errors.jsonl` 持久化记录；接入 `bridge.py`、`guard_engine.py`、`hook_runner.py`、`acp_store.py` 关键异常站点，并在 `bili.py doctor --json` 暴露 `recent_errors`。
- **R5 工程化基础设施（`pyproject.toml`、`.github/workflows/ci.yml`、`tests/test_v43_suite.py`）**：补充跨平台 CI 矩阵、ruff 基础配置与独立 v4.3 测试套。
- **R6 会话级动态 Token 估算校准（`cost_model.py`、`acp_store.py`）**：新增 `calibrate_token_ratio()`（中位数比率，夹紧 `[0.6, 1.8]`，样本不足返回 `1.0`）与 `estimate_tokens_calibrated()`。
- **R7 真实成本估算 USD 与模式报表（`cost_model.py`、`agy_benchmark.py`、`bili.py cost`）**：内置主流模型家族单价（支持 `pricing.json` 覆写），输出 `actual_usd`、`cache_saved_usd`、`compress_saved_usd` 与 `total_saved_usd`。
- **R8 压缩保真度黄金评测集（`eval_harness.py`、`bili.py eval`）**：在 `800/1200/2000/6000` 预算下量化评估改口纠偏、铁律保留与混合测试失败抽取召回率。
- **R9 可选 `T2→T3` 混合语义蒸馏（`llm_distill.py`、`acp_store.py`）**：默认严格关闭（零 LLM 消耗）；启用后支持 OpenAI 兼容/本地 Ollama 语义合并，失败或返回过短自动回退零耗蒸馏。
- **R10 记忆槽位可视化与冲突交互（`acp_store.py`、`mcp_server.py`、`bridge.py`、`dashboard.html`）**：`pack_memory`/`preview_compact` 返回 `slot_budget` 槽位分布；控制台渲染预算堆叠条与 `[SUSPECTED_SUPERSEDED]` 冲突处理按钮，双端对齐 `app_resolve_pin_conflict`。
- **R11 跨会话经验联邦检索（`global_lessons.py`、`bili.py lessons`）**：轻量 SQLite + FTS5（带 LIKE 回退）全球经验库，支持去重写入、标签/工作区过滤检索与清理。
- **R12 非 Windows 平台降级闭环（`composer_dispatch.py`）**：新增 `notify_compact_ready()` 跨平台剪贴板复制（`pbcopy`/`wl-copy`/`xclip`/`xsel`）与桌面通知（`osascript`/`notify-send`）降级引导。

---

## v4.2.0 (2026-12-27)

### AI 互相论证（方案 C）全量落地：P0 止血修复、记忆分层与槽位预留、Hook 5.3x 提速与安全体验加固
- **P0 确定性缺陷修复（`acp_store.py`、`smart_compressor.py`、`guard_engine.py`、`handoff_export.py`）**：
  - 移除 `_init_db()` 启动时无条件将 `100000/128000` 会话预算重置回 `512000` 并清空 `last_nudge_tier`/`urgent_nudge_counter` 的破坏性迁移。
  - `build_extractive_episode_fold()` 混合测试结果（如 `2 passed, 1 failed`）不再清空 `unresolved_errors`；`user_goals` 与 `turn_conclusions` 改为固定保留最新有效项，其余按时间顺序在预算余量内补入（杜绝丢末轮纠偏）。
  - `set_session_keepalive_mode()` 改为原子 UPSERT，不再将 `TOOL_RUNNING`/`LLM_INFLIGHT` 覆盖为 `IDLE`。
  - `wal_id` 与 `att_id` 追加 `secrets.token_hex(3)` 杜绝同进程 1ms 主键碰撞。
  - `inspect_compact_dispatch_safety()` 在延迟到达的 `CHECKPOINT` 落地时自动解除 `circuit_broken`；`tick_auto_compact()` 记录真实 `sealed_cp_id`。
  - `run_watchdog_cycle()` 接入共享 `.watchdog_cycle.lock` 非阻塞文件锁，序列化 `sidecar:watchdog` 与 `mcp:watchdog` 防止双巡检竞态。
  - `handoff_export.py` 脱敏规则补齐 JWT (`eyJ...`)、`github_pat_`/`ghu_`/`ghs_`、Slack `xoxb-`、HTTP `Basic `、URL `user:pass@` 与数据库 URI 凭据。
- **记忆恢复包预留与约束分层（`acp_store.py`）**：
  - `pack_memory` 新增最高优先级独立槽位 `latest_request`，确保在 `800 / 1200 / 2000 / 6000` 字预算下即使存在旧检查点与多条长 Pin 也同时保留最新用户指令与只读铁律。
  - 区分持久铁律（`invariant` / `auto_rule`）与阶段性目标（`task_goal` / `auto_goal`）；当最新指令含改口/否定/转向词时，对命中的旧目标 Pin 仅标注 `[SUSPECTED_SUPERSEDED]` 并降权（绝不删除原文），旧检查点目标标注 `[historical]`，并在 `preview_compact` 返回 `conflicts` 与 `latest_request_present`；支持 `ACP_DISABLE_CONSTRAINT_LAYERING=1` 一键回退。
- **Hook 端到端性能提速 5.3x–7.5x（`hooks.json`、`hook_runner.py`、`acp_store.py`）**：
  - `PostToolUse` 收窄 `matcher` 至实际需要状态追踪/失效/遥测/经验沉淀的工具，并在 `hook_runner.py` 延迟导入核心模块与 fast-skip 无关工具；`ACPStore._init_db()` 引入 `PRAGMA user_version = 410` 快路径并仅在初始化时设置持久化 `PRAGMA journal_mode=WAL`。
  - 隔离实测（8 次）：`PostToolUse`（`node -> python`）中位数由 `1269.2ms`（P95 `1866.1ms`）降至 `240.0ms`（P95 `249.5ms`）。
- **双端动作对齐、桌面悬浮窗/UIA/前端与规则瘦身（`bridge.py`、`dashboard.html`、`context_estimator.html`、`chatbar_widget.py`、`composer_dispatch.py`、`agy_fast.py`、`agy_utils.py`、`rules/AGENTS.md`）**：
  - `bridge.py` `app_set_keepalive` 补齐 `max_pings` 参数对齐 MCP 端。
  - `dashboard.html` 转义 `usage_percent` 并在 MCP-App 轮询补齐 `reqCid` 校验；`context_estimator.html` 补齐 `"`/`'` 转义并统一版本号。
  - `chatbar_widget.py` popover 定位改为基于所在显示器的 Win32 工作区（防副屏裁切）。
  - `composer_dispatch.py` 在两次 `Enter` 间均复核前台窗口仍为 Antigravity，并在 `probe_composer_uia` 校验 `_LAST_GOOD_HWND` 存活。
  - `agy_fast.py` 在 `os.replace` 前复核 `orig_mtime_ns`/`orig_size` 缩小 TOCTOU 窗口；`agy_utils.py` 扩展裸 PowerShell cmdlet 走 `-EncodedCommand` 路由。
  - 精简 `rules/AGENTS.md`（约减重 57% Turn-0 体积），对齐 `extreme-12k` 12KB 首读规则并改用 `py -3` / `run_py.mjs` 示例避免 Windows Store 桩报错。

---

## v4.1.0 (2026-12-25)

### 全量采纳 AI-ROADMAP 优化任务（01–09）：WAL 安全闭环、双端一致、压缩回执、离线交接包、面板稳定性与版本统一
- **01 回退记录会话隔离（`guard_engine.py`、`acp_store.py`、`dashboard.html`）**：`list_edit_wal` 默认 `scope="session"`，空会话或无记录直接返回 `[]`（不再回退全局）；执行回退前严格校验 `conversation_id` 与规范化 `workspace_root`；无会话 CLI 模式要求显式指定 `wal_id` 和 `--workspace`；切换会话立即清空旧按钮，`scope_mismatch` 自动刷新列表。
- **02 回退前只读预览与冲突保护（`guard_engine.py`、`agy_fast.py`、`dashboard.html`）**：WAL 载荷逐项记录 `after_sha256`、`orig_sha256`、`write_target` 与符号链接标记；新增 `preview_rollback_apply_edits` 分组返回 `restore / delete / changed / missing / unknown`；确认时复检全部文件，冲突整批中止，旧快照缺指纹仅允许预览或 `另存副本`；执行前暂存当前内容、禁止吞掉删除异常、失败尝试补偿。
- **03 批量写入失败语义加固（`agy_fast.py`、`guard_engine.py`）**：分离预检通过项与失败项（`best_effort` 严格跳过并发改动文件）；配置 WAL 回调但持久化失败时默认中止；`edit_wal` 新增 `status` 状态机（`prepared / committed / partial / aborted / legacy`）与 `items_json`；失败尝试补偿并区分写盘失败（`stage="write"`）与写后校验失败（`stage="verify"`）。
- **04 双端面板动作对齐（`mcp_server.py`、`bridge.py`）**：补齐 MCP 端缺失的 `app_rollback_edit`、`app_add_skeleton_rule`、`app_remove_skeleton_rule`，并双端统一新增 `app_preview_rollback`、`app_save_rollback_copy`、`app_preview_compact`，均返回含 `action_result` 的快照。
- **05 优先级记忆打包器（`acp_store.py`）**：新增纯函数 `pack_memory(sections, max_chars)`，预留闭合标签、`Recovery Protocol` 与省略提示；按 目标 → 下一步 → Pins → 决策 → 修改文件 → LSM 块 → FTS5 索引 分配空间；超小预算返回 `skipped=True`（杜绝负切片）。
- **06 压缩预览与结果回执（`acp_store.py`、`guard_engine.py`、`dashboard.html`）**：新增只读 `preview_compact` 与「预览」按钮；新增 `attempt_id` 回执跟踪 `checkpoint_saved -> dispatched -> checkpoint_observed -> rehydrated | timeout`，区分延迟到达事件，超时不自动重发，绝不假称模型已读。
- **07 跨 AI 离线交接包（`handoff_export.py`、`bili.py`）**：新增 `python bili.py handoff-export --conversation-id ID [--out DIR] [--write]`，默认预览、`--write` 创建新目录且禁止覆盖；输出字段一致的 `HANDOFF.md` 与 `context.json`，自动脱敏敏感信息并剔除绝对路径。
- **08 面板防过期与自适应降频（`dashboard.html`）**：请求携带 `sessionEpoch` 丢弃切换后的过期响应；空闲时基于非时钟字段稳定性指纹逐步退避 `1.5s -> 6s`，聚焦/切换/操作立即恢复 `1.5s`，保留轻量本地会话切换检测。
- **09 版本号统一与联合体检增强（`plugin.json`、`package.json`、`hook_runner.py`、`bili.py`）**：以 `plugin/plugin.json` 为单一版本来源，统一当前版本至 `4.1.0`；`hook_runner.py` 运行时读常量无 Git 子进程；`bili.py doctor --json` 新增 `source_version`、`installed_version`、`sidecar_version`、`source_commit`、`version_mismatch` 与 `version_warnings`。

---

## v4.0.1 (2026-12-22)

### Sidecar 常驻 Worker + 多客户端联合体检 + 膨胀 Top 5 / WAL 回退 / 自动经验沉淀
- **Sidecar 常驻 Python JSON-Lines Worker（`sidecars/watchdog/main.mjs`、`bridge.py`）**：将 1.5s 轮询与操作由每次冷启动 `spawn(python)` 改为复用单常驻子进程（保留旧一次性 stdin 兼容，异常/超时自动重启）。
- **UIA 自动 `/compact` 多语言兼容与 `CHECKPOINT` 闭环确认（`composer_dispatch.py`、`guard_engine.py`）**：扩展中英文输入框与容器特征兜底，缓存上次命中 `hwnd`，新增 `probe_composer_uia()` 与 `verify_compact_checkpoint()` 确认真实生成新 `CHECKPOINT`。
- **多客户端目录修复与挂件按前台窗口切换数据源（`acp_store.py`、`chatbar_widget.py`）**：新增 `candidate_app_data_dirs()`、优化 `default_app_data_dir()` 优先级，移除挂件环境变量污染，新增 `--app-data-dir`，双开时自动跟随前台窗口 `exe` 切换目录。
- **控制台新增「本轮膨胀 Top 5」「WAL 一键回退」「Auto-Lessons 自动经验沉淀」与 `>150k` 读图软提醒（`dashboard.html`、`guard_engine.py`、`hook_runner.py`、`acp_store.py`）**。
- **`bili.py doctor` 升级为多客户端联合体检**：同步检查 `antigravity` / `antigravity-ide` / `antigravity-cli` 三目录、`agentapi` 与 UIA 探测状态。
- 对齐 `README.md` 18+ 语言骨架及悬浮挂件相关说明（注：v3.7 曾短暂移除的悬浮挂件已在后续版本恢复并持续维护）。

---

## v4.0.0 (2026-12-09)

### 极致自动压缩闭环：18 语言源头 Skeleton 强控 + 空闲超阈值自动真 `/compact`
- **前端源头控流升级——18 语言 `agy_outliners` 骨架强控（`guard_engine.py`）**：
  - 将 `PreToolUse` 大文件拦截引擎从单语言 Python AST 全面升级为 **18+ 语言 `agy_outliners` `mode="skeleton"` 签名骨架引擎**（覆盖 TS/JS、Vue/Svelte、Astro、Python、GDScript、Go、Rust、Java/Kotlin/C#/Swift/C++/Dart、SQL、Dockerfile、Terraform、JSON/YAML 等，支持 UTF-16/GB18030 只读解码），首读直出导入与函数签名骨架（削减 **75%–90%** 原始体积，二连读自动放行绝不死锁）。
  - 新增 **`extreme-12k` 极致读配额档位**（代码 `12 KB` / 补丁 `48 KB` / 日志 `6 KB`，大行号切片收紧至 `>12KB & >240 行`）与 **120 秒滑动窗口突发读流控（Burst Read Guard）**：短时连读 `≥3` 个中等代码文件（或累计 `≥32KB`）时自动首读切骨架并引导改用 `quick_outline(mode="skeleton")`、`read_slices(symbols=...)` 或 `research` 子代理。
  - **极致模式 CLI 强限流（`hook_runner.py`）**：开启极致闭环后，自动将 `cli_filter.py` 内联输出上限进一步收紧至 **`2.4 KB`**（全量原文依旧 100% 无损归档 FTS5 知识库），显著延缓窗口膨胀速度。
- **后端无人值守自动清窗——空闲超阈值自动真 `/compact`（`guard_engine.py`、`watchdog_sidecar.py`）**：
  - Watchdog Sidecar 巡检引擎 `tick_auto_compact()` 新增 **`auto_compact_dispatch`** 能力：当上下文超过目标预算阈值（目标预算默认**自适应模型容量**，阈值默认 `80%`，可按需切换 `100K / 200K / 512K`）并完成全量 LSM 零耗折叠 + 7 段式 `acp_handoff.md` 续接点封存后，可自动通过 `composer_dispatch.py` 触发原生 `/compact` 真正清空物理窗口，下轮 `PreInvocation` 自动无损回注全部 Pins、修改账本与 LSM 记忆树。
  - **6 重铁律防误触安全护栏**：① 全局无活跃 `LLM_INFLIGHT` / `TOOL_RUNNING` 任务（绝不打断正在执行中的回复）；② 仅作用于**当前最新活跃的交互式主标签页**（绝不跨标签误发）；③ 严格跳过后台子代理；④ 会话需稳定空闲 `20s..900s`；⑤ 强校验 OS 前台窗口确认为 Antigravity（切到浏览器/其他应用时静默跳过且不消耗冷却，切回 Antigravity 自动补发）；⑥ 单会话 **10 分钟（600s）防循环冷却**。
- **一键总开关、CLI 预设与全量测试验证（`dashboard.html`、`bili.py`、`test_acp.py`）**：
  - 控制台「配额护栏与设置」新增 **「极致自动压缩闭环 (18语言骨架 + 突发流控 + 空闲自动 /compact)」** 一键总开关、独立的 **「空闲超阈值自动发送 /compact（真清窗）」** 开关、`80%` 阈值档位与 `12KB` (`extreme-12k`) 读档位（目标上下文预算默认保持**自适应**），顶部压缩徽章实时显示 **`极致闭环`**。
  - CLI 新增 `python bili.py autocompress extreme`、`--dispatch-compact on|off`、`--threshold 80` 与 `python bili.py mode extreme-12k`，并完整保留 `python bili.py widget` 与 `chatbar_widget.py` 低 CPU 优化。
- **额外安全与 Windows 可靠性加固（吸收 `agy-fast v0.3.5` 与 `agy-dart v1.21.13–15`）**：
  - **Windows PowerShell 5.1 退出码传播 & 混合编码防乱码（`agy_utils.py`、`cli_filter.py`）**：PowerShell 子进程统一改用 `-EncodedCommand` 并显式检查 `$LASTEXITCODE` 与 `$?`，根治 `run_checks` / `apply_edits(verify)` / `cli_filter` 在失败时误报退出码 `0` 的问题；新增 `decode_process_output()`（UTF-8 优先 + Windows GB18030/codepage 回退）。
  - **子进程环境变量安全净化（`agy_utils.py`、`agy_fast.py`）**：新增 `build_safe_child_env()`，默认剥离 `ANTIGRAVITY_CSRF_TOKEN` 与常见云/AI 密钥环境变量（支持 `AGY_FAST_PRESERVE_ENV=1` 按需透传），防止测试脚本或搜索子进程意外读取宿主凭证。
  - **`batch_search` 全模式敏感路径过滤（`agy_fast.py`、`guard_engine.py`）**：将 `is_sensitive_file` 接入 `glob`、`fuzzy`、`rg` 与 Python fallback 检索链路，阻止通过批搜索枚举 `.env` / 私钥文件。
  - **文件读缓存内容 SHA-256 指纹校验（`guard_engine.py`）**：为 `file_reads` 幂等迁移 `content_sha256` 列，文件被同长度改写并恢复旧 `mtime` 时自动刷新重复读去重与 `diff_read` 缓存。
  - **修复 `PreInvocation` 振荡检测长期误报刷屏（`guard_engine.py`、`hook_runner.py`）**：
    - 之前 `analyze_kv_cache_and_loops()` 全会话累积历史命令失败与编辑次数且永不随 `CHECKPOINT`、`/compact`、命令成功（`exit 0`）或切换话题清零，导致早期出现过几次失败与编辑后，后续无关回合仍持续弹出 `⚠️ Billion-Context 振荡检测`。
    - 现改为仅在最近活跃窗口（最新 `CHECKPOINT`/`/compact` 之后、最近 40 步与最近 2 个用户回合内）追踪**连续未解决的命令失败**（匹配行首真实退出码，任意 `exit 0` 即清零连败计数），并在 `hook_runner.py` 增加同签名 10 分钟去重，彻底消除陈旧误报与重复刷屏。
  - **修复自动发送 `Ctrl+L` 在对话聚焦时误收起 Antigravity Agent 面板的问题（`guard_engine.py`、`hook_runner.py`、`dashboard.html`、`bili.py`）**：
    - 经实测 `workbench.desktop.main.js` 源码验证，Antigravity IDE 中 `Ctrl+L`（`antigravity.toggleChatFocus`）绑定了 `shouldCloseWhenFocused: true`：只要焦点刚好停留在 Agent 对话栏（看回复时高频出现），后台发 `Ctrl+L` 会直接调用 `togglePanel()` 把整个右侧对话栏收起、且导致 `/compact` 未能键入。
    - 现将 `auto_compact_dispatch` 与 `extreme_auto_compress` 彻底解耦并默认关闭（`False`），保留无副作用的全自动 `T1→T2→T3` 折叠、自动铁律 Pins 提取与 `80%` 静默 `acp_handoff.md` 封存（UI 提示就绪后直接手打 `/compact` 即可，不关闭面板）。
  - **修复自动压缩开启后模型仍催促手动 `/compact` 与未打开面板时 Watchdog 离线的问题（`hook_runner.py`、`mcp_server.py`、`guard_engine.py`、`watchdog_sidecar.py`）**：
    - 开启 `auto_compact_dispatch` / `extreme_auto_compress` 后，常规阈值区（`< max(92, threshold + 10)%`）不再向模型系统提示注入 `advise /compact`（避免模型在回答末尾反复催促手动执行 `/compact`，同时省去前缀污染），仅在极端未空闲超过 `92%` 时兜底提醒；
    - 常驻的 `mcp_server.py` 主进程现内置基于 `data_dir` 非阻塞 OS 锁（`.watchdog_fallback.lock`）的**单实例兜底 Watchdog 线程**：当控制台面板未打开或 Antigravity 重启导致 `sidecar:watchdog` 心跳超时 `>45s` 时自动接管后台巡检（触发空闲自动 `/compact` 与续温），一旦打开面板恢复 `sidecar:watchdog` 即自动让位。
  - **融合 `Antigravity-agy-dart v1.21.26–27` 与知识库/长对话深度优化（`agy_outliners.py`、`agy_fast.py`、`cli_filter.py`、`acp_store.py`、`guard_engine.py`、`dashboard.html`、`chatbar_widget.py`、`bili.py`）**：
    - **核心铁律自动置顶入 Pins（零 LLM）**：`auto_compress_sweep()` 与 `chatbar_widget` 封存前自动从历史用户输入识别明确约束铁律（如「严禁 / 必须 / 死锁 / 以后默认」等）幂等提取入 `pins`（单范围上限 `12` 条），防止数十次压缩后核心约束遗忘。
    - **自动清窗等待可调 + 默认 10s 极速 + 高水位 8s 加速**：新增 `auto_compact_idle_sec`（默认 **`10s 极速`**，控制台与 `bili.py autocompress --idle-sec` 可选 `10s / 20s / 45s`），上下文达到 `≥ 88%` 时自动缩短等待至 `8s` 快速释放窗口；控制台顶栏与悬浮挂件 [chatbar_widget.py](plugin/scripts/chatbar_widget.py) 实时显示 Watchdog 在线状态（`巡检(mcp)`/`巡检(sidecar)`）、探测熔断与自动清窗倒计时及 Pins 数。
    - **Markdown 章节 Token 估算大纲 + `read_slices` 大文件有界流式扫描（`agy-dart #35`）**：Markdown 大纲附带每节行数、估算 Token 与 `read_slices` 按段直取提示；大于 `256 KB` 的纯切片文件仅流式扫描到目标行上限，并对单切片（`360` 行）/总切片（`900` 行）/单行长度（`600` 字符）做渲染防抖动保护。
    - **Windows CLI 管道流分离与超时告警透传（`agy-dart #34`）**：`cli_filter.py` 改用独立 `stdout/stderr` 捕获线程 + `taskkill /F /T` 进程树清理 + `--timeout`，并将不完整/超时/截断记录写入 `acp_handoff.md` 避免跨压缩丢失。
    - **无工作区回退推断 + 后台探测 3 失败 120s 熔断器（`agy-dart #42`、`#43`）**：缺省工作区时依次从启动快照与已改文件反推目录并区分 Git 仓与非 Git 知识库；`agentapi` 后台探测增加可执行 preflight 与 3 次失败后 120s 自动熔断保护。
  - 新增 `test_v40_auto_compact_suppresses_manual_nudge_and_mcp_watchdog_fallback` 与 `test_v40_auto_pins_idle_accel_md_outlines_bounded_slices_cli_pipe_and_circuit`，全部 **21/21** 单元与端到端测试、语法校验与真实 GUI/Web/CLI 实测全绿通过。

---

## v3.9.0 (2026-12-09)

### 完整融合移植 GitHub `INK-Q/agy-fast v0.3.5` 全部功能（纯 Python 3.12 零依赖）
- **新增第 5 个批处理工具 `quick_outline` 与 18+ 语言模块化大纲 + `skeleton` 骨架引擎（`core/agy_outliners.py`）**：
  - 完整覆盖 **TS/JS**（含 Express/Fastify 路由与 `describe`/`it` 测试块）、**Vue / Svelte SFC**、**Astro**、**HTML**、**CSS/SCSS/Less**、**Python**（含 Flask/FastAPI 路由、`@dataclass`、`@pytest.fixture` 装饰器元数据）、**Godot GDScript (`.gd`)**、**Go**、**Rust**、**Java / Kotlin / C# / Swift / C / C++ / Dart**、**Shell**、**Markdown**、**JSON / YAML**、**SQL**、**Dockerfile/Containerfile**、**Protobuf**、**GraphQL** 与 **Terraform/HCL**。
  - 支持 `mode="skeleton"` 仅输出导入与函数/类签名骨架（省去函数体），配合水填充预算分配、1 行截断摘要，以及 **BOM UTF-16 LE/BE** 与 **GB18030 只读解码回退**。
- **全面升级 `read_slices`**：在保留 Billion-Context `repo_map`（PageRank 仓库地图）与 FTS5 超限归档的基础上，补齐 **`symbols` 符号体直读**（`"path::sym1,Cls.m"` / `"path#sym"`，含类方法与 Rust `impl` 规范化）、**`lineRanges` 紧凑行段**（`"path:1-40,60-80"`，兼容 Windows 盘符）与裸字符串自动包数组容错。
- **全面升级 `batch_search` 至 7 大查询模式（`core/agy_fast.py`）**：
  - 新增 **`symbol` 定义优先分桶检索**（`definitions → exports/imports → usages → tests/comments`）、**`related` 4 路关联发现**（`Imports` / `Imported by` / `Tests` / `Git co-change`）与 **`enclosing: true`**（自动展开命中的最内层函数/类块）；
  - 完整支持 16 条加固只读 Git 子命令（`status / diff / log / show / branch / rev-parse / ls-files / ls-tree / blame / shortlog / describe / tag --list / remote -v / grep / rev-list / cat-file`）、逐条 `path` 跨目录/跨仓查询、`fileType`、`multiline`、`outputMode`（`content` / `files_with_matches` / `count`）、`sortBy`（`path` / `mtime`）、`contextLines <= 20`、默认跳过 lockfile / `*.min.*` / `*.map`（显式 `glob` 或单文件 `path` 自动放行）、共享 `dir_cache` 限预算扫描、`AGY_FAST_SEARCH_ENGINE=auto|rg|python` 路由与私有 `spills/` 溢写。
- **全面升级 `apply_edits`（融合 WAL `rollback_id` 撤销）**：
  - 新增 **`create` / `overwrite`**（WAL 撤销可自动删除新建文件）、**`bestEffort: true`** 按文件原子提交、**`startLine`/`endLine` 行窗 + 全局唯一偏移 `≤50` 行自动纠偏（`auto-shifted`）**、**`diff: true`（`±2` 行紧凑差异）**、懒加载 JSON 字符串 `edits` 兼容、`oldText`/`newText` 别名容错、自重叠目标拦截、Tab/空格错位可见 `→` 诊断、进程内写锁 + 写前过期快照检测、`.git` 元数据与软链逃逸拦截（`AGY_FAST_ALLOW_OUTSIDE_CWD=1` 可覆写）、非 UTF-8 文件写入拦截，以及内联 `verify`（默认 `CI=1`、首行 `[VERIFY FAILED]` 徽章、失败源码上下文自动回填、watch 超时提示与溢写）。
- **全面升级 `run_checks`**：上限提至 **12 条命令**，新增 **`concurrency`（1..8）**、共享 **150s MCP 预算**、**`failFast: true`**（首败即中止剩余任务）、默认 **`CI=1`**、Windows 白名单 CLI 冗余 PowerShell 透明解包、`compact` 1 行通过摘要 + exit-0 警告信号标签、Pino/Bunyan/Maven/pytest 噪声折叠、POSIX 信号（`SIGKILL/SIGSEGV/SIGABRT`）与 Windows NTSTATUS（`0xC0000005` 等）崩溃诊断、失败错误源码自动回填（`hydrate_error_context`）、双编码 JSON 命令自愈与超限溢写（`core/agy_utils.py`）。
- **MCP 协议、宿主兼容与 `SessionStart` 全面加固（`core/agy_compat.py`、`core/agy_snapshot.py`、`server/mcp_server.py`）**：
  - 新增双向 JSON-RPC **`roots/list`** 自动探测工作区、全绝对路径 `cwd` 智能推断与插件目录/`$HOME`/根目录防误扫保护；支持 `--tools` 子集暴露、`--schema-compat=minimal` 严格子集裁剪与宿主版本兼容矩阵；
  - `SessionStart` 新增 **`<1ms` 24KB 规则截断预警**、`pyproject.toml`/`Cargo.toml` 行首锚定表头防误报、`Env=` 锚点与 `git status -uno` 超时降级；`install.py` 自动保留用户自定义 `rules/*.local.md`。
- **Swarm/子代理直调 CLI、流式离线基准分析与维护命令全量移植（`core/agy_cli.py`、`core/agy_benchmark.py`、`bili.py`）**：
  - 支持 `python plugin/server/mcp_server.py --cli <search|outline|slice|edit|check>` 与 `python bili.py cli ...`（含 `--json-b64`、`--from-file`、`--stdin`、内联 `edit --path --old --new`）；
  - 新增 `bili.py swarm-brief`、`bili.py mcp-config`、`bili.py config`、增强 `bili.py doctor --json`（含 `rg`、溢写缓存、24KB 规则体检与本地存储盘点），并将 `bili.py benchmark` 升级为流式 JSONL 分析器（支持 `--since/--days/--recent/--split-usage/--before/--after/--surfaces`、逻辑操作打包率、双条件 `Actionable Diagnostics`）；
  - 升级 `rules/AGENTS.md` 融合混合路由表、`<150k` vs `>150k` 读图卫生与 Swarm CLI 指引，15/15 单元与端到端测试全绿通过。

---

## v3.8.2 (2026-12-09)

### 修复自动发送 `/compact` 走剪贴板粘贴未激活斜杠命令胶囊的问题
- **实测根因定位**：`v3.8.1` 已成功通过 `Ctrl+L` 自动聚焦输入框并提交文本，但实测发现 Antigravity 富文本输入框对整段 `Ctrl+V` 粘贴的 `/compact ` 仅按普通纯文本发送，不会弹出斜杠命令联想菜单将其转换为原生 `/compact` 命令胶囊。
- **改用逐字 Unicode 键入 + 双回车触发斜杠命令胶囊（`core/composer_dispatch.py`）**：
  - `Ctrl+L` 聚焦输入框后，改用 `KEYEVENTF_UNICODE` 逐字键入 `/compact`（无尾随空格，**100% 免疫中文输入法且完全不触碰用户剪贴板**），激活 Antigravity 原生斜杠联想菜单；
  - 停顿 `280ms` 后发送第 1 次 `Enter` 选中 `/compact` 命令胶囊，再停顿 `240ms` 发送第 2 次 `Enter` 正式提交触发真正的原生 `CHECKPOINT` 压缩。

---

## v3.8.1 (2026-12-09)

### 修复「手动压缩」自动发送 `/compact` 走 `sendMessage` 误唤醒模型的问题
- **实测根因定位**：在 Antigravity 实机验证中，确认 `window.sidecar.agent.sendMessage("/compact")`（以及 `agentapi send-message [--as-user]`）会将 `/compact` 作为 `<SYSTEM_MESSAGE>` / 普通文本唤醒模型，而**不会**触发 Antigravity 输入框的原生 `/compact` 压缩（`CHECKPOINT`）。
- **纯标准库 Antigravity 原生输入框 `/compact` 发送器（`core/composer_dispatch.py`）**：
  - 点击「手动压缩」后，后端先完成全量零耗 LSM 折叠并保底生成最新续接点（`cp000xx` + `acp_handoff.md`）；
  - 随后严格校验当前前台窗口确认为 Antigravity（防误触任何其他应用），自动调用 Antigravity 官方快捷键 `Ctrl+L`（macOS 为 `Cmd+L`）聚焦聊天输入框、免疫中文输入法写入 `/compact `（若原剪贴板为文本则自动备份并在提交后无损恢复；若为图片/二进制则改用 `KEYEVENTF_UNICODE` 零污染写入），最后自动 `Enter` 提交触发真正的原生 `/compact` 压缩。
  - 若前台窗口不是 Antigravity 或平台不支持自动键入，自动复制 `/compact` 至剪贴板并给出清晰原因提示。

---

## v3.8.0 (2026-12-09)

### 新增「手动压缩」一键自动生成续接点并发送 `/compact`
- **一键闭环压缩工作流（零手动输入 `/compact`）**：在控制台点击 **「手动压缩」** 按钮时，按严格顺序执行：
  1. 后端先完成全量零耗 3 级 LSM 折叠/蒸馏（`T1→T2→T3`），并**强制保底生成最新 7 段式无损续接点**（`cp000xx` 与 `acp_handoff.md`，即使当前无新增可折叠区间也确保续接点已落盘）。
  2. 控制台立即刷新遥测状态，随后自动通过 Antigravity 原生对话消息桥接（Sidecar 侧边栏 `window.sidecar.agent.sendMessage("/compact")` / MCP App `ui/message`）向当前会话**自动发送 `/compact` 指令**，彻底免去手动输入 `/compact`；压缩完成后下一轮对话将自动触发 `<acp-memory-rehydration>` 无损回注。
  3. 增加防连点锁与按钮执行态反馈（`压缩并发送中…`），并在不支持绑定会话输入框的全局视图下自动复制 `/compact` 到剪贴板并给出清晰提示。
- **解除 Sidecar 交互限制**：清理 `sidecars/watchdog/sidecar.json` 中冗余的 `allows_user_interactions: false` 字段，保障 Sidecar 侧边栏交互式发送消息畅通。
- **Windows CLI 降噪细节优化**：`cli_filter.py` 在 Windows PowerShell 执行层设置 `$ProgressPreference = 'SilentlyContinue'`、`-OutputFormat Text` 并过滤残留 `#< CLIXML` 进度标签，进一步消除无关输出噪音。

---

## v3.7.0 (2026-12-09)

### 深度重构自动压缩引擎（彻底解决“和正常 `/compact` 没啥区别”）
- **全命令实时源头压降 (`cli_filter.py --cmd-b64`)**：突破旧版仅匹配 10 个无管道/无分号命令的局限，改用 Base64 + PowerShell `-EncodedCommand`（强制 UTF-8 编码与精确退出码保留），透明覆盖绝大多数非交互命令（支持 `|` 管道、`;` 组合、`$var`、`python/node/git/pytest/npm/rg/Get-Content/docker logs` 等）；超限输出（常规 `6 KB` / `100K` 或高压模式 `3.6 KB`）**进入物理上下文前即实时压缩**，全量原文自动无损归档至本地 FTS5 知识库，显著拉慢窗口膨胀速度。
- **压力自适应 Read Guard + 行号切片重复读去重**：为带 `StartLine..EndLine` 的 `read_file` 补齐未变更切片重复读去重；开启自动压缩后，在 `100K` 小窗模式或占用 `≥72%` 时自动收紧大文件/超长切片上限，首读先返精准 AST/符号骨架（二连读放行），真正减少进入物理轨迹的 Token。
- **修复 `/compact` 后无损记忆回注漏触发 & 强化回注保真度**：
  - 修复旧版依赖 `≥60K` 跌幅导致 `<60K`（如 `100K` 模式）漏回注、以及遭遇网络 EOF 重试时一次性标志被吞掉的 Bug；改为直接核验 `transcript.jsonl` 最新 `CHECKPOINT` 后是否已实际落盘 `<acp-memory-rehydration`，**100% 不漏发、抗 EOF 重试**。
  - 回注前自动补折 `CHECKPOINT` 前所有未归档旧区间，并将回注包升级至 **6,000 字符高保真结构化锚点**（完整保留工作区 Pins、当前目标/下一步、修改文件与测试状态、T3→T2→T1 分层记忆树及真实决策、FTS5 知识库条数与 `decompress` 还原指引），同时在聊天流输出零前缀污染 UI 确认卡。
- **修复 `auto_compress_sweep()` 统计键名 Bug 并升级零耗抽取算法**：修复 `raw_tokens_estimate` 键名不匹配导致归档 Token 恒显 `0` 的问题；升级 `build_extractive_episode_fold()` 区分已编辑文件与只读文件、抽取每轮最终结论与真实决策/修复/测试结果；降低 `Stop`/`PreInvocation` 自动折叠门槛并修正 `invocationNum == 0` 触发判定。
- **100K 小窗目标模式与压缩收益可视升级**：控制台 Card 1 支持直接按 `100K / 200K` 目标预算展示进度条与动态红线阈值（`75% / 82% / 88%`），Card 3 明确拆分展示 **「源头直省」** 与 **「LSM 归档」**。

### 修复 Orchestrator 多模型模式保活误按 `4h` 触发 & 缓存学习污染
- **分模型族独立 KV 追踪 + 自动识别 Orchestrator 模式（如 `4n` 审查 + `4h` 执行）**：不再让执行器最后一步 `4h` 覆盖整个会话的 `model_name` 与 TTL；自动识别同会话混用的 Planner 主模型（如 `gemini-4-neon`, 60 分钟）与 Executor 执行模型（如 `gemini-4-hydrogen`, 5 分钟），**默认按主模型 (`4n`, 60m) 计算倒计时与自动续温**，彻底修复在 Orchestrator 模式下每 4 分钟误按 `4h` 保活的问题（控制台同步新增「主模型优先 / 最短 TTL」策略开关与 Orchestrator 状态横幅）。
- **修复 `-xhigh` / `-tiered` 模型族归一化与 `model_cache_ttl` 历史污染**：归一化合并 `gemini-4-neon-xhigh → gemini-4-neon`、`gemini-4-hydrogen-tiered-high → gemini-4-hydrogen`；排除 `<300s`、重启/压缩边界及部分命中的伪冷启动样本，启动时自动清洗修复已被误降级的历史 `model_cache_ttl` 记录。
- **拦截子代理会话误保活**：新增 `is_subagent_transcript()`，彻底禁止 Watchdog 对已结束的无用户输入子代理会话（如图片/后台子代理）发送 `"Reply with OK only."`。

---

## v3.6.1 (2026-12-02)

### 核心修复与体验优化
- **修复后台巡检经 `agentapi` 误唤醒对话的问题**：实测确认 Antigravity 的 `agentapi send-message <cid> "/compact"` 会作为 `<SYSTEM_MESSAGE>` 唤醒模型，而非执行输入框斜杠命令 `/compact`。现将超阈值后台巡检升级为**纯静默全量 LSM 折叠 + 自动封存 7 段式 `acp_handoff.md` 续接点**（0 误唤醒、0 Token 消耗），确保用户随时在输入框执行 `/compact` 时毫秒级无损释放物理窗口并自动回注记忆。
- **完善自动 + 手动双模式文档与版本号同步**：同步 `plugin.json`、Sidecar Watchdog、原生控制台、Hook 引导横幅与发布校验和至 `v3.6.1`，12/12 单元与端到端测试全绿通过。

---

## v3.6.0 (2026-12-02)

### 完整实现 `ranxianglei/billion-context` 自动压缩上下文引擎（自动 + 手动双模式并行）
- **全自动 3 级 LSM 零耗压缩引擎（`auto_compress`，默认开启）**：新增 `auto_compress_sweep()`，在 `Stop` 回合结束、`PreInvocation` 压力上升以及后台 Watchdog 轮询时，`<20ms` / `0 Token` 自动执行 `T1 片段折叠 → T2 里程碑蒸馏 → T3 纪元浓缩`，硬保护近期工作尾，并通过零前缀污染 UI 提示告知用户。
- **超阈值自动 `/compact` 物理窗口释放 + 无损记忆回注（`auto_compact`，默认开启）**：新增 `tick_auto_compact()`（带 10 分钟防循环冷却，且仅在会话空闲 `≥15s` 时执行，绝不打断活跃任务）；当上下文达到可配置阈值（`75% / 82% / 88%`，默认 `82%`）或自定义预算时，自动先完成 LSM 全量封存与 7 段式 `acp_handoff.md` 续接点，再通过 `agentapi` 触发 `/compact` 释放真实物理窗口，下轮对话由 `PreInvocation` 自动回注 `<acp-memory-rehydration>`，随时可用 `decompress` 无损还原原文。
- **支持 `100K` 小窗口目标预算模式**：控制台与 CLI 新增目标上下文预算设置（`自适应 / 100K / 200K / 512K`），复刻 `ranxianglei/billion-context`“100K 窗口即可承载超长会话”的工作流。
- **完整保留并强化手动压缩控制**：控制台顶部新增「一键手动压缩」主按钮（同步保留单区间「折叠」「蒸馏」「生成续接点」）；MCP `compress` 新增 `auto_condense` 与 `auto_sweep` 操作；CLI 新增 `python bili.py compress [--compact]` 与 `python bili.py autocompress on|off`。

---

## v3.5.0 (2026-12-02)

### 深度自检 Bug 修复
- **修复 Windows PowerShell 下 `cli_filter.py` 透明降噪命令报错**：`PreToolUse` 重写 `run_command` 时，Windows 改为使用 PowerShell 安全的 `& '...'` 单引号调用语法（POSIX 端改为 `shlex.quote`），彻底修复含空格 Python 路径（如 `C:\Program Files\Python312\python.exe`）在 PowerShell 中直接执行触发语法错误的问题。
- **修复 `/compact` 文本误触发强制压缩回注**：`PreInvocation` 改为严格匹配以 `/compact` 开头的斜杠命令，避免在普通对话中仅仅提及 `/compact` 就误清 `cli_dedup_cache` 并触发假压缩回注。
- **修复 Sidecar Watchdog 守护潜在死锁**：为 `sidecars/watchdog/main.mjs` 的 `tickWatchdog()` 补齐 15 秒超时强杀保护，防止单次子进程挂起导致 `watchdogBusy` 永久锁死、后续心跳与自动续温停摆。
- **移除桌面悬浮窗 / 输入栏小组件**：全面移除 `chatbar_widget.py`、`desktop_widget.py`、`launch_widget.pyw`、`start_widget.bat`、对应 `SessionStart` 自启钩子、`app_toggle_widget` MCP 工具与 `bili.py widget` 命令，聚焦原生 Sidecar 控制台以进一步精简架构。
- **修复 `PreInvocation` 振荡检测未读取跨会话学习 TTL 的偏差**，并同步清理插件内遗留的 `v3.0 / 3.2.1` 版本字样。

### 融合 GitHub 开源生态高价值能力（零新增 MCP 工具，保持 Turn-0 精简）
- **PageRank 依赖图仓库地图（借鉴 `MCK564/token-context-mcp` & Aider Repo-Map）**：纯 Python 标准库解析跨语言 import 依赖图并执行 12 轮 PageRank 排序，输出核心架构文件与符号骨架（`≤ 8.8 KB`）；通过 `read_slices(repo_map=True, focus_query=...)` 与 `python bili.py map` 调用。
- **`apply_edits` 原子 WAL 撤销回滚（借鉴 `BobbyCats/agy-hyper`）**：每次非演练批量编辑自动在本地 SQLite `edit_wal` 表留存精确原字节快照（保留最近 25 批）并返回 `rollback_id`；通过 `apply_edits(rollback_id=...)` 或 `python bili.py undo` 一键原子还原全部文件。
- **零开销紧凑 MCP 响应 + 超限自动入库 FTS5（借鉴 `MStock2025/mcp-context-cleaner` & `mksglu/context-mode`）**：自动剥离 MCP 工具返回 JSON 的冗余缩进与 `null` 字段以节省 25%–35% 响应 Token；`batch_search` / `read_slices` 超出 8.8 KB 上限时自动将全量原文归档至 FTS5 知识库并附带 `source_id` 检索提示。

---

## v3.4.0 (2026-12-01)

### 深度融合 `INK-Q/agy-fast` 高速本地批处理引擎（纯 Python 3.12 零依赖单进程）
- **新增原子批量编辑工具 `apply_edits`**：支持单轮跨最多 50 个文件执行多 hunk 批量修改；落盘前在内存完成全量校验、重复匹配与重叠冲突检测（任意报错 0 文件受影响），保留原始 CRLF/LF 换行符与 UTF-8 BOM，提供 Tab/空格缩进错位诊断；自带工作区越界与敏感文件护栏、支持 `dry_run` 预演与可选行内 `verify` 命令，修改成功后自动同步失效 `file_reads` 缓存并登记 Watchdog 已改文件账本。
- **强化 `batch_search`（并发 20 条 + `fuzzy` + 只读 `git` + `rg` 自动加速）**：新增 `fuzzy` 模糊路径/文件名打分检索与严格白名单只读 `git` 查询（`status / log / diff / branch / show`，禁用 hooks）；自动探测本地 `rg`（ripgrep）加速文本与正则搜索，无 `rg` 无缝回退纯 Python 标准库。
- **扩展 `read_slices` 多语言符号大纲至 40 文件**：补齐 Dart/Flutter、Kotlin、Swift、C/C++、C#、TOML/INI 等语言结构识别，不拆分多余工具以保持 Turn-0 前缀精简。
- **升级 `SessionStart` 轻量工作区快照（`<50ms / ≤1.5KB`）**：新增 2 层浅目录树、构建/测试脚本自动探测（`package.json / pyproject.toml / Cargo.toml / go.mod / Makefile`）以及本地 Git 分支与最近 3 条提交摘要。
- **新增离线基准分析 `python bili.py benchmark`**：离线统计本地转录日志，对比加速会话与基线会话的平均回合数、工具调用数、单轮 Token 与缓存命中率。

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
