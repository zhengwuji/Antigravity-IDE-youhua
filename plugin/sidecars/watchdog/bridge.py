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
        if args.get("max_pings") is not None:
            guard.update_settings({"keepalive_max_pings": int(args["max_pings"])})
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
        sess = store.resolve_session(cid) if cid != "__empty__" else None
        tx_path = sess.get("transcript_path") if sess else None
        pre_tok = 0
        if sess:
            try:
                pre_tok = int((store.get_status(cid, detail="compact").get("telemetry") or {}).get("physical_prompt_tokens") or 0)
            except Exception:
                pre_tok = 0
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
        audit = store.preview_compact(cid).get("audit", {})
        sw_res["audit"] = audit
        sw_res["rehydration_ready"] = bool(audit.get("safe"))
        sw_res["compact_command"] = "/compact"
        if not sw_res["rehydration_ready"]:
            sw_res["compact_dispatch"] = {"dispatched": False, "reason": "恢复包未通过完整性检查"}
        elif bool(args.get("dispatch_compact", False)):
            if callable(dispatch_fn):
                sw_res["compact_dispatch"] = dispatch_fn("/compact")
            else:
                sw_res["compact_dispatch"] = dispatch_composer_compact(
                    "/compact",
                    allow_hotkey_fallback=False,
                    transcript_path=tx_path,
                    verify_checkpoint_sec=float(args.get("verify_checkpoint_sec") or 0.0),
                )
        else:
            sw_res["compact_dispatch"] = {"dispatched": False, "method": "skipped", "reason": "未请求自动发送"}
        if cid and cid != "__empty__":
            try:
                att = guard.record_compact_attempt(
                    conversation_id=cid,
                    source="manual",
                    pre_tokens=pre_tok,
                    checkpoint_id=str(sw_res.get("checkpoint_id") or ""),
                    transcript_path=tx_path,
                    dispatched=bool((sw_res.get("compact_dispatch") or {}).get("dispatched")),
                    dispatch_result=sw_res.get("compact_dispatch"),
                )
                sw_res["attempt_id"] = att.get("attempt_id")
                sw_res["compact_attempt"] = att
            except Exception as exc:
                from core.error_journal import record_silent_error
                record_silent_error("bridge.record_compact_attempt", exc, data_dir=store.data_dir, context={"cid": str(cid or "")})
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = sw_res
        return snap

    if action == "app_continuity":
        from core.continuity import studio
        return {"action_result": studio(store, cid, args)}

    if action == "app_preview_compact":
        max_c = int(args.get("max_chars") or 6000)
        pv = store.preview_compact(conversation_id=cid, max_chars=max_c)
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = pv
        return snap

    if action == "app_resolve_pin_conflict":
        pin_id = str(args.get("pin_id") or "").strip()
        resolution = str(args.get("resolution") or "").strip()
        res = store.resolve_pin_conflict(pin_id=pin_id, resolution=resolution)
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = res
        return snap

    if action == "app_preview_rollback":
        wal_id = args.get("wal_id") or None
        ws_root = args.get("workspace_root") or None
        pv = guard.preview_rollback_apply_edits(
            wal_id=wal_id,
            conversation_id=None if cid == "__empty__" else cid,
            workspace_root=ws_root,
            require_scope=True,
        )
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = pv
        return snap

    if action == "app_save_rollback_copy":
        wal_id = str(args.get("wal_id") or "").strip()
        ws_root = args.get("workspace_root") or None
        res_copy = guard.save_rollback_copy(
            wal_id=wal_id,
            conversation_id=None if cid == "__empty__" else cid,
            workspace_root=ws_root,
            require_scope=True,
        )
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = res_copy
        return snap

    if action == "app_rollback_edit":
        wal_id = args.get("wal_id") or None
        ws_root = args.get("workspace_root") or None
        rb_res = guard.rollback_apply_edits(
            wal_id=wal_id,
            conversation_id=None if cid == "__empty__" else cid,
            workspace_root=ws_root,
            require_scope=True,
        )
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = rb_res
        return snap

    if action == "app_add_skeleton_rule":
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            raise ValueError("Missing path for app_add_skeleton_rule")
        rule_res = guard.add_force_skeleton_path(raw_path)
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = rule_res
        return snap

    if action == "app_remove_skeleton_rule":
        raw_path = str(args.get("path") or "").strip()
        rule_res = guard.remove_force_skeleton_path(raw_path)
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = rule_res
        return snap

    raise ValueError(f"Unknown action: {action}")


def _serve_loop() -> None:
    """Persistent JSON-Lines worker loop reusing ACPStore instances across Sidecar polls."""
    stores: dict[str, ACPStore] = {}
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        req_id: Any = None
        try:
            req = json.loads(raw)
            if not isinstance(req, dict):
                raise ValueError("Request must be a JSON object")
            req_id = req.get("id")
            action = str(req.get("action") or "snapshot")
            args = req.get("args") or {}
            if not isinstance(args, dict):
                args = {}
            data_dir = req.get("data_dir") or None
            store_key = str(data_dir or "__default__")
            store = stores.get(store_key)
            if store is None:
                store = ACPStore(data_dir=data_dir)
                stores[store_key] = store
            res = handle_action(store, action, args)
            out_obj = {"id": req_id, "ok": True, "result": res}
        except Exception as exc:
            out_obj = {"id": req_id, "ok": False, "error": str(exc)}
        sys.stdout.write(json.dumps(out_obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def main() -> None:
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass
    if "--serve" in sys.argv[1:]:
        _serve_loop()
        return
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
