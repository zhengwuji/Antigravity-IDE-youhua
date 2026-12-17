"""Pure-Python JSON bridge for the Billion Context Studio Sidecar Web UI."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

SIDECAR_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SIDECAR_DIR.parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core.acp_store import ACPStore  # noqa: E402
from core.composer_dispatch import dispatch_composer_compact  # noqa: E402


def handle_action(
    store: ACPStore,
    action: str,
    args: dict[str, Any],
    dispatch_fn: Any = None,
) -> dict[str, Any]:
    guard = store.get_guard()
    cid = args.get("conversation_id")
    if isinstance(cid, str):
        cid = cid.strip() or "__empty__"
    else:
        cid = "__empty__"

    if action in ("snapshot", "app_refresh_estimator"):
        return store.get_estimator_snapshot(conversation_id=cid)

    if action == "app_update_settings":
        guard.update_settings(args.get("settings") or {})
        return store.get_estimator_snapshot(conversation_id=cid)

    if action == "app_set_keepalive":
        mode = str(args.get("mode") or "off")
        if cid and cid != "__empty__":
            guard.set_session_keepalive_mode(cid, mode)
        else:
            guard.update_settings({"keepalive_mode": mode})
        return store.get_estimator_snapshot(conversation_id=cid)

    if action == "app_create_checkpoint":
        cp = store.create_checkpoint(conversation_id=cid, reason="studio_sidecar", write_artifact=True)
        return {"checkpoint_id": cp["checkpoint_id"], "artifact_path": cp.get("artifact_path")}

    if action == "app_build_rescue":
        return guard.build_rescue_brief(conversation_id=cid)

    if action == "app_search_context":
        q = str(args.get("query") or "")
        hits = store.search_context(query=q, conversation_id=cid, scope="all", workspace_wide=True, limit=10)
        for vh in guard.ctx_vault_search(q, limit=5):
            hits["hits"].append(
                {
                    "source": "vault",
                    "ref": vh["source_id"],
                    "title": f"{vh['label']} · {vh['heading']}",
                    "snippet": vh["snippet"][:360],
                }
            )
        hits["total_hits"] = len(hits["hits"])
        return hits

    if action == "app_purge_vault":
        guard.ctx_purge(scope=str(args.get("scope") or "stale"), conversation_id=cid)
        return store.get_estimator_snapshot(conversation_id=cid)

    if action == "app_audit_prefix":
        sess = store.resolve_session(cid) if cid != "__empty__" else None
        ws_dir = sess.get("cwd") if sess else None
        return guard.audit_prefix_and_skills(workspace_dir=ws_dir, conversation_id=sess.get("conversation_id") if sess else None)

    if action == "app_kv_audit":
        lim = int(args.get("limit") or 12)
        return guard.build_kv_quota_audit(conversation_id=None if cid == "__empty__" else cid, limit=lim)

    if action == "app_auto_fold":
        fold_res = store.auto_fold_episode(
            conversation_id=cid,
            range_ref=args.get("range_ref") or None,
        )
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = fold_res
        return snap

    if action == "app_auto_distill":
        dist_res = store.auto_distill_blocks(
            conversation_id=cid,
            block_ids=args.get("block_ids") or None,
        )
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = dist_res
        return snap

    if action == "app_manual_compress":
        sw_res = store.auto_compress_sweep(
            conversation_id=cid,
            max_folds=8,
            create_checkpoint=True,
            include_prior_epochs=True,
            reason="manual_sidecar_compress",
        )
        if not sw_res.get("checkpoint_id"):
            cp = store.create_checkpoint(
                conversation_id=cid,
                reason="manual_sidecar_compress",
                write_artifact=True,
            )
            sw_res["checkpoint_id"] = cp.get("checkpoint_id")
            sw_res["artifact_path"] = cp.get("artifact_path")
            sw_res["checkpoint_created"] = bool(sw_res["checkpoint_id"])
        sw_res["rehydration_ready"] = True
        sw_res["compact_command"] = "/compact"
        if bool(args.get("dispatch_compact", False)):
            if callable(dispatch_fn):
                sw_res["compact_dispatch"] = dispatch_fn("/compact")
            else:
                sw_res["compact_dispatch"] = dispatch_composer_compact("/compact", allow_hotkey_fallback=False)
        else:
            sw_res["compact_dispatch"] = {"dispatched": False, "method": "skipped", "reason": "未请求自动发送"}
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = sw_res
        return snap

    raise ValueError(f"Unknown action: {action}")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    raw = sys.stdin.read().strip()
    req = json.loads(raw) if raw else {}
    action = str(req.get("action") or "snapshot")
    args = req.get("args") or {}
    data_dir = req.get("data_dir") or None
    store = ACPStore(data_dir=data_dir)
    res = handle_action(store, action, args)
    sys.stdout.write(json.dumps(res, ensure_ascii=False))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
