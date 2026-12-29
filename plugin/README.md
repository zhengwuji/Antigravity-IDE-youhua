# Billion Context Studio (V1) for Google Antigravity

Native **Extreme Auto-Compression Closed Loop + Full `agy-fast v0.3.5` Local Batch Acceleration + Orchestrator-Aware Adaptive KV-Cache Protector + Watchdog Sidecar** plugin for Google Antigravity, fusing [`ranxianglei/billion-context`](https://github.com/ranxianglei/billion-context), [`INK-Q/agy-fast`](https://github.com/INK-Q/agy-fast), and [`zou172866/Antigravity-agy-dart`](https://github.com/zou172866/Antigravity-agy-dart) in pure Python 3.12 stdlib (zero external dependencies).

## Included Customizations

- **Extreme Auto-Compression Closed Loop (`V1`)**:
  - **Source-Side 18-Language Skeleton Read Guard (`extreme-12k`)**: Oversized unranged reads, oversized ranged slices, and sliding-window burst reads (`>=3` medium files / `>=32KB` in 120s) return signatures-only 18-language `agy_outliners` skeletons on 1st strike (cutting intake by 75–90%; 2nd strike passes through cleanly).
  - **2.4KB Adaptive CLI Cap**: Automatically tightens `cli_filter.py` inline output ceiling to `2.4 KB` in Extreme mode (`3.6 KB` under 100K/high-pressure, `6 KB` normal) while archiving full logs to FTS5 Vault.
  - **Idle Over-Threshold Auto Real `/compact`**: Watchdog Sidecar monitors interactive non-subagent tabs; when idle (`20s..900s`), zero active LLM/tool turns exist, occupancy breaches threshold (default `80%` of adaptive model window, or optional `100K/200K/512K`), and Antigravity is foreground, it seals LSM + `acp_handoff.md` and auto-dispatches real `/compact` (10-min anti-loop cooldown) followed by 100% lossless post-`/compact` rehydration.
- **MCP Server (`billion-context_acp`, 0-byte stderr, canonical sorted `tools/list`, bidirectional `roots/list`, `--tools`, `--schema-compat=minimal`, `--cli`)**:
  - **Full `agy-fast` Acceleration**: `quick_outline` (18+ languages, `outline`/`skeleton`), `read_slices` (`repo_map`, `outlines`, direct `symbols` bodies, `slices`, `lineRanges`), `batch_search` (all 7 modes: `text`/`regex`/`symbol`/`related`/`glob`/`fuzzy`/16 read-only `git`, `enclosing`, `multiline`, `fileType`, default noise skip, spill-on-overflow), `apply_edits` (50 files atomic/`bestEffort`, `create`/`overwrite`, `startLine`/`endLine` with `<=50`-line drift auto-recovery, `diff`, JSON-string compat, inline `verify` with `CI=1` & error hydration, plus WAL `rollback_id`), `run_checks` (12 cmds, `failFast`, `CI=1`, compact pass summary + exit-0 signals, crash signal/NTSTATUS labels, error hydration, spill).
  - **ACP Context Compression & Vault**: `acp_status`, `compress`, `decompress`, `search_context`, `pin_context`, `handoff_checkpoint`, `ctx_index`, `ctx_execute`, `ctx_rescue`, `ctx_purge`.
  - **Billion Context Studio UI**: `context_estimator_ui` (Linear Dual-Theme console + Extreme Auto-Compress master toggle + one-click manual compress with automatic checkpoint & `/compact` dispatch).
- **Native Watchdog Sidecar (`sidecars/watchdog/`)**: Always-on background daemon evaluating Orchestrator-aware adaptive auto-keepalive, auto-compact seal & idle real `/compact` dispatch, and Studio Web UI bridge.
- **Lifecycle Hooks (`hooks.json`)**: `SessionStart` (fast `<50ms` `<=1.5KB` workspace snapshot + 24KB rule-cap check + host compat + continuity ledger), `PreToolUse` (18-language skeleton read quota & burst guard, diff-read guard, universal Base64 CLI filter, secret guard), `PostToolUse`, `PreInvocation` (zero-prefix-pollution UI alerts + bulletproof post-`/compact` lossless rehydration), and `Stop`.
- **Always-On Rule, Skill & Subagent**: `rules/AGENTS.md` (with `rules/AGENTS.local.md` preservation), `skills/acp-context-management/SKILL.md`, and `agents/context-curator.md`.

## V1 任务与记忆

- **自动新建会话**　默认开启。正常结束一轮且达到动态压缩阈值时，若最新回复以独立的 `- [~] 任务` 行结束，插件通过宿主 agentapi 在当前项目请求新会话。只接力明确进行中的授权工作，待办建议、等待确认、报错或中止不触发。每次人工输入最多自动接力一次，同项目冷却 10 分钟。新会话须在 2 分钟内通过项目、来源和交接包校验。启动失败或宿主不支持时保留原会话和原有压缩机制。模型调用可能消耗额度。设置中可关闭“自动新建会话”。

在控制台顶部展开 **任务与记忆**。新版本不需要额外的模型密钥。已有显式设置优先于默认值。

- **续接任务**　使用 `- [ ]`、`- [~]`、`- [x]` 标注待办、进行中和已完成。面板跟踪最近 16 项，同名任务按最新状态更新。每轮正常结束后自动保存通过校验的脱敏交接包（可通过 auto_handoff 关闭），在同一项目的新会话输入“继续上次任务”。最近一份本地交接包有效期为 24 小时，也可检查后手动复制。Git 对比仅检查已跟踪文件的状态，不比较文件内容。
- **压缩检查**　检查最终文本中的最新指令和关键规则。预算不足会精简重试，仍不完整时阻止插件发送压缩指令。IDE 自身发起的压缩不受此限制。面板同时显示各类信息的完整保留数量。
- **七种策略**　自动、编程、调试、研究、规划、省钱、保真按会话保存。自动模式依据最新指令选择优先顺序。当前压缩周期至少有 3 次正增长后，用最近最多 8 个轮次差值的正值中位数预测余量，触发阈值最多提前 10 个百分点。
- **减少重复**　小文件的完整差异不超过 140 行、6000 字节且小于文件的 65% 时优先展示差异，重复请求可强制整读。重复命令、报错和交替操作仅提示。排行根据最近 200 次工具事件估算，重复参数可能包含合理重试，金额按配置费率估算。
- **项目记忆**　笔记来自工作区 Pin，可单独停用。经验按工作区检索，180 天前的经验不自动推荐。可停用或恢复单条推荐。转向指令会标记旧目标，原文仍保留。
- **维护**　面板可比较最近 50 个检查点，并检查数据库、近期异常和编辑后的测试记录。每日巡检清理 7 天前的读取与命令缓存，分批压缩超过 30 天的事件与检查点元数据。保留原始归档和用户文件。查看诊断时，旧版检查点缺失的字段显示为缺少快照。
