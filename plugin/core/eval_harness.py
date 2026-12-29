"""Deterministic golden evaluation harness for Billion-Context compression fidelity."""

from __future__ import annotations

from typing import Any

from core.acp_store import pack_memory
from core.smart_compressor import build_extractive_episode_fold

DEFAULT_BUDGETS = (800, 1200, 2000, 6000)


def build_golden_scenarios() -> list[dict[str, Any]]:
    """Return built-in synthetic scenarios verifying recall of critical facts under tight budgets."""
    cases = [
        {
            "id": "redirect_plus_invariant",
            "title": "最新改口纠偏 + 只读铁律 + 长 Pin 挤压",
            "sections": {
                "conversation_id": "eval_conv_1",
                "covered_tokens": 185000,
                "latest_request": ["不要修改生产数据库配置，改为只写单元测试并输出报告"],
                "goal": ["[historical] 原计划：迁移生产数据库 schema"],
                "next_steps": ["补充单元测试覆盖并运行 regress"],
                "pins": [
                    {"id": "p1", "text": "[自动铁律] 严禁删除用户既有文件或覆盖未提交改动"},
                    {"id": "p2", "text": "[SUSPECTED_SUPERSEDED] 目标：迁移生产数据库"},
                    {"id": "p3", "text": "背景说明：" + ("冗余架构细节 " * 35)},
                    {"id": "p4", "text": "历史记录：" + ("旧接口兼容性备注 " * 35)},
                ],
                "decisions": ["保留 v1 API 兼容层，不破坏旧客户端"],
                "modified_files": ["tests/test_unit.py", "plugin/core/guard_engine.py"],
                "blocks": [
                    {"id": "b001", "text": "T2 Milestone: 完成鉴权修复"},
                    {"id": "b002", "text": "T1 Capture: 排查 SQLite 锁竞争"},
                ],
                "meta": {"blocks_total": 2, "pins_total": 4, "vault_sources": 5},
            },
            "must_include": ["不要修改生产数据库配置", "严禁删除用户既有文件"],
            "must_not_break_tags": True,
            "min_budget_for_must": 800,
        },
        {
            "id": "mixed_test_failure_fold",
            "title": "混合测试结果（2 passed, 1 failed）不丢失未解决报错",
            "steps": [
                {"step_index": 0, "type": "USER_INPUT", "content": "修复 login 超时问题，必须保留旧 token 兼容。"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "已编辑 plugin/core/auth.py 并运行测试。"},
                {"step_index": 2, "type": "GENERIC", "content": "2 passed, 1 failed\nFAIL: test_refresh_expired_token AssertionError"},
                {"step_index": 3, "type": "USER_INPUT", "content": "别改 retry 次数上限，先修 refresh 过期分支。"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "content": "收到，保留 retry 上限不变，正在定位 refresh 过期分支。"},
            ],
            "expected_keywords": ["先修 refresh 过期分支"],
            "require_unresolved_error": True,
        },
    ]
    # Different critical slots compete with long historical context at four budgets.
    fixtures = [
        ("latest_request", "撤销部署，只写测试"), ("latest_request", "Stop editing. Audit only."),
        ("latest_request", "不要修改 PATH，改为检查 C:/项目"), ("latest_request", "只保留第二次改口"),
        ("pins", "禁止删除任何未提交改动"), ("pins", "Never publish credentials"),
        ("pins", "保留 v1.0 API"), ("pins", "只读模式不可写盘"),
        ("goal", "修复中文文件名乱码"), ("goal", "恢复昨天中断的迁移"),
        ("goal", "验证跨会话恢复"), ("goal", "修复超时但保留重试"),
        ("next_steps", "重新执行 pytest -k checkout"), ("next_steps", "核对 git status"),
        ("next_steps", "待办：补偿失败事务"), ("next_steps", "验证回滚结果"),
        ("decisions", "保留 SQLite WAL"), ("decisions", "使用 UTC+8"),
        ("decisions", "禁用外部 API"), ("decisions", "基线取第二个检查点"),
        ("modified_files", "tests/带空格 文件.py"), ("modified_files", "src/α.ts"),
        ("modified_files", "last_test=FAIL"), ("modified_files", "pkg/core.go"),
        ("blocks", "TimeoutError: transport"), ("blocks", "T3 保留祖先节点"),
        ("blocks", "T2 请求按时间排序"), ("blocks", "Error ENOENT"),
    ]
    for i, (key, text) in enumerate(fixtures):
        cases.append(dict(id=f"{key}_{i}", title=text, must_include=[text], must_not_break_tags=True,
                          sections={key: [text, "历史记录"*1800], "vault_info": ["older"*800]}))
    return cases


def run_eval_harness(budgets: tuple[int, ...] = DEFAULT_BUDGETS) -> dict[str, Any]:
    """Run all built-in golden fidelity scenarios and return quantified recall & violations."""
    scenarios = build_golden_scenarios()
    results: list[dict[str, Any]] = []
    violations: list[str] = []
    total_checks = 0
    passed_checks = 0

    for sc in scenarios:
        if "sections" in sc:
            per_budget: list[dict[str, Any]] = []
            for b in budgets:
                packed = pack_memory(sc["sections"], max_chars=int(b))
                txt = str(packed.get("text") or "")
                hits = [kw for kw in sc["must_include"] if kw in txt]
                missing = [kw for kw in sc["must_include"] if kw not in txt]
                tag_ok = (
                    (not sc.get("must_not_break_tags"))
                    or bool(packed.get("skipped"))
                    or ("<acp-memory-rehydration" in txt and txt.rstrip().endswith("</acp-memory-rehydration>"))
                )
                len_ok = len(txt) <= int(b)
                recall = len(hits) / max(1, len(sc["must_include"]))
                should_pass = int(b) >= int(sc.get("min_budget_for_must", 800))
                ok = tag_ok and len_ok and (not should_pass or not missing)
                total_checks += 1
                if ok:
                    passed_checks += 1
                else:
                    violations.append(f"{sc['id']}@{b}: missing={missing}, tag_ok={tag_ok}, len_ok={len_ok}")
                per_budget.append({
                    "budget": int(b),
                    "chars": len(txt),
                    "skipped": bool(packed.get("skipped")),
                    "recall": round(recall, 4),
                    "missing": missing,
                    "tag_ok": tag_ok,
                    "len_ok": len_ok,
                    "passed": ok,
                })
            results.append({"id": sc["id"], "title": sc["title"], "kind": "pack_memory", "budgets": per_budget})
        elif "steps" in sc:
            fold = build_extractive_episode_fold(sc["steps"], {"files": ["plugin/core/auth.py"], "decisions": [], "errors": []}, 2400, "s00000..s00004")
            blob = " ".join(
                [
                    str(fold.get("summary") or ""),
                    " ".join(str(x) for x in (fold.get("decisions") or [])),
                    " ".join(str(x) for x in (fold.get("unresolved_errors") or [])),
                ]
            )
            missing = [kw for kw in sc.get("expected_keywords", []) if kw not in blob]
            has_err = ("FAIL:" in blob) or ("Error" in blob) or ("failed" in blob.lower()) or bool(fold.get("unresolved_errors"))
            ok = (not missing) and (not sc.get("require_unresolved_error") or has_err)
            total_checks += 1
            if ok:
                passed_checks += 1
            else:
                violations.append(f"{sc['id']}: missing={missing}, has_unresolved_error={has_err}")
            results.append({
                "id": sc["id"],
                "title": sc["title"],
                "kind": "episode_fold",
                "passed": ok,
                "missing": missing,
                "has_error_signal": has_err,
            })

    return {
        "ok": len(violations) == 0,
        "total_checks": total_checks,
        "passed_checks": passed_checks,
        "pass_rate": round(passed_checks / max(1, total_checks), 4),
        "violations": violations,
        "scenarios": results,
    }


def format_eval_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"=== Billion Context Compression Fidelity Eval ({report['passed_checks']}/{report['total_checks']} passed, {report['pass_rate']*100:.1f}%) ===",
    ]
    for sc in report.get("scenarios") or []:
        if sc["kind"] == "pack_memory":
            parts = [
                f"{b['budget']}c:{'OK' if b['passed'] else 'FAIL'}({b['recall']*100:.0f}%)"
                for b in sc["budgets"]
            ]
            lines.append(f"  - [{sc['id']}] {sc['title']} -> {' | '.join(parts)}")
        else:
            lines.append(
                f"  - [{sc['id']}] {sc['title']} -> {'OK' if sc['passed'] else 'FAIL'} "
                f"(error_signal={sc['has_error_signal']})"
            )
    if report.get("violations"):
        lines.append("Violations:")
        for v in report["violations"]:
            lines.append(f"  ! {v}")
    return "\n".join(lines)
