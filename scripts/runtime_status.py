"""Read-only deployment checks. Prints counts and status, never credentials."""
from __future__ import annotations

import argparse
import collections
import json
import os
import sqlite3
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scout_v2.candidate_store import read_candidates
from scout_v2.state_store import business_now


def verify_feishu_repos(root: Path) -> dict:
    from scout_v2 import feishu_bitable as fb
    from scripts.monitor_prs import build_repo_rows
    from scout_v2.roster import paused_repos, repo_key

    table_id = fb.load_binding(root).get("repo_table_id")
    if not table_id or not fb.configured(root):
        raise SystemExit("Feishu repository table binding is not ready")
    rows = build_repo_rows(root)
    paused = paused_repos(root)
    expected = {row["repo"].lower(): fb.repo_row_to_fields(row) for row in rows}
    for repo, fields in expected.items():
        if repo_key(repo) in paused:
            fields[fb.REPO_PARTICIPATION] = fb.REPO_TRACK_ONLY
    records = list(fb.record_pages(fb._binding_app_token(root), table_id))
    labels = [fb._key_label((row.get("fields") or {}).get("键")).lower() for row in records]
    actual = set(labels)
    if len(expected) != 72 or len(labels) != 72 or actual != set(expected):
        raise SystemExit(f"Feishu repo mismatch: {len(labels)} rows, "
                         f"missing={sorted(set(expected) - actual)}, extra={sorted(actual - set(expected))}")
    for record, label in zip(records, labels):
        fields = record.get("fields") or {}
        for key in ("仓库类型", "参与状态"):
            if fb._key_label(fields.get(key)) != expected[label][key]:
                raise SystemExit(f"Feishu repository field mismatch: {label} {key}")
    return {"rows": len(labels), "exact_match": True,
            "formal": sum(r["pool"] == "formal" for r in rows),
            "honor": sum(r["pool"] == "honor" for r in rows),
            "issue_scanning": sum(f[fb.REPO_PARTICIPATION] == fb.REPO_SCANNING for f in expected.values())}


def inspect(root: Path) -> dict:
    from scout_v2.repo_policy import PolicyEngine

    config = yaml.safe_load((root / "configs/repositories.yaml").read_text(encoding="utf-8"))
    repos = {k: v for k, v in config["repositories"].items() if not v.get("internal")}
    policy, _ = PolicyEngine.load(root)
    queue = read_candidates(root, missing_ok=False)
    now = business_now()
    result = {"business_time": now.isoformat(), "repositories": len(repos),
              "formal_repositories": sum(e.get("pool") == "formal" for e in repos.values()),
              "honor_repositories": sum(e.get("pool") == "honor" for e in repos.values()),
              "automatic_repositories": sum(policy.repo_lane(repo) == "open" for repo in repos),
              "daily_cap": policy.max_claims_per_day,
              "queue": dict(collections.Counter(e.get("status") for e in queue.values()))}
    from scout_v2.console_models import runtime_limit
    from scout_v2.feishu_bitable import load_binding
    from scout_v2.state_store import staged_candidate_count
    result["waiting_candidates"] = staged_candidate_count(queue)
    result["candidate_pool_size"] = runtime_limit(root, "candidate_pool_size", 10)
    result["pr_followup_enabled"] = False
    from scout_v2.state_store import repair_dispatch_capacity
    from scout_v2.feishu_bitable import PR_RECORD_SYNC_SECONDS, FULL_TABLE_SYNC_SECONDS
    result["dispatch_capacity"] = repair_dispatch_capacity(root, policy.tz_name, policy.max_claims_per_day)
    result["pr_record_sync_seconds"] = PR_RECORD_SYNC_SECONDS
    result["other_table_sync_seconds"] = FULL_TABLE_SYNC_SECONDS
    result["model_settings_layout"] = load_binding(root).get("model_table_layout")
    for filename, key, query, args in [
        ("scout_v2.sqlite3", "starts_today", "SELECT COUNT(*) FROM claim_days WHERE day=?", (now.date().isoformat(),)),
        ("scout_v2.sqlite3", "published_today", "SELECT COUNT(*) FROM publications WHERE day=?", (now.date().isoformat(),)),
        ("scout_v2.sqlite3", "pending_publication", "SELECT COUNT(*) FROM publications WHERE day IS NULL", ()),
        ("issue_inbox.sqlite3", "pending_screening", "SELECT COUNT(*) FROM inbox WHERE done_version<version", ()),
    ]:
        db = root / "state" / filename
        if db.exists():
            with sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True) as conn:
                try:
                    result[key] = conn.execute(query, args).fetchone()[0]
                except sqlite3.OperationalError as exc:
                    if "no such table: publications" not in str(exc):
                        raise
                    result[key] = 0
        else:
            result[key] = 0
    latest = {}
    path = root / "state/worklog.jsonl"
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            action = str(record.get("action") or "")
            if action.startswith("dashboard_bitable_sync"):
                latest[action] = {"at": record.get("ts"), "result": str(record.get("result"))[:300]}
    result["table_sync"] = latest
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(os.environ.get("OSSCOUT_DASHBOARD_ROOT", "/data")))
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--edge", action="store_true")
    parser.add_argument("--screening", action="store_true")
    parser.add_argument("--feishu-repos", action="store_true")
    args = parser.parse_args()
    result = inspect(args.root)
    if args.feishu_repos:
        result["feishu_repos"] = verify_feishu_repos(args.root)
    if args.screening:
        from scout_v2.workers.openjev import OpenJevClient
        sample = {"title": "Synthetic parser crash with empty input",
                  "body": "The attached two-line reproduction makes parse([]) raise IndexError. "
                          "Expected an empty result. A focused unit test covers this path.",
                  "comments": [], "linked_pull_requests": [],
                  "screening_context_version": 2,
                  "repo_rules": "No private-disclosure or coordination rule applies to this synthetic non-security parser example.",
                  "prerequisite_pull_requests": []}
        result["screening_probe"] = OpenJevClient().score_issue(sample)
        result["intent_screening_probes"] = {}
        for language, offer in (
            ("zh", "如果没有正在进行的同类工作，我愿意提交一个聚焦该问题的修复和回归测试。"),
            ("en", "If nobody is working on this, I would like to submit a focused fix and regression test."),
        ):
            result["intent_screening_probes"][language] = OpenJevClient().score_issue({
                **sample, "body": sample["body"] + "\n\n" + offer,
                "reporter_offered_fix": None,
            })
        # Live model scores vary; preserve semantic mismatches as diagnostics.
        # Deployment checks service availability, not a fixed probability outcome.
        if any(probe.get("usable") is True for probe in result["intent_screening_probes"].values()):
            result["intent_screening_warning"] = "Live intent sample classification differed from expectation"
        cases = json.loads((Path(__file__).resolve().parents[1] /
                            "tests_v2/fixtures/nov15_screening_cases.json").read_text(encoding="utf-8"))
        result["policy_screening_probes"] = {}
        for name, source, merged in (("private_disclosure", "dify_private_disclosure", None),
                                     ("prerequisite_open", "qwen_prerequisite", False),
                                     ("prerequisite_merged", "qwen_prerequisite", True)):
            case = cases[source]
            probe = {"repo": case["repo"], "number": case["number"], "title": case["title"],
                     "body": case["body"], "reporter": case["reporter"],
                     "reporter_association": case["author_association"], "reporter_type": case["reporter_type"],
                     "comments": case["comments"], "screening_context_version": 2,
                     "repo_rules": case.get("security_policy", ""), "prerequisite_pull_requests": []}
            if merged is not None:
                # Controlled counterfactuals exercise chronology, without fetching
                # or mutating the real issue or its dependency.
                probe["prerequisite_pull_requests"] = [{"repo": case["repo"], "number": 16598,
                    "kind": "pull_request", "state": "closed" if merged else "open", "merged": merged}]
            verdict = OpenJevClient().score_issue(probe)
            result["policy_screening_probes"][name] = {key: verdict.get(key) for key in
                ("usable", "blocking_gate", "reason", "model")}
        expected = result["policy_screening_probes"]
        if (expected["private_disclosure"].get("blocking_gate") != "private_disclosure"
                or expected["prerequisite_open"].get("blocking_gate") != "unmet_prerequisite"
                or expected["prerequisite_merged"].get("blocking_gate") in ("unmet_prerequisite", "prerequisite_unknown")):
            result["policy_screening_warning"] = "Live policy sample classification differed from expectation"
    if args.edge:
        from scout_v2.edge_reads import edge_read
        expected = {"status", "issue-context", "pr-snapshot", "repository-policy",
                    "competition-search", "reference-fact", "feishu-record-index"}
        status = edge_read(args.root, "status", {})
        if not status or status.get("complete") is not True or status.get("ingress") is not True or not expected <= set(status.get("routes", [])):
            raise SystemExit("Cloudflare authenticated edge routes not ready")
        result["edge"] = {"authenticated": True, "durable_ingress": True, "routes": sorted(expected)}
    if args.worker:
        import urllib.request
        cfg = yaml.safe_load((args.root / "configs/cloudflare.yaml").read_text(encoding="utf-8"))
        token = os.environ.get("CF_API_TOKEN") or cfg.get("api_token")
        prefix = (f"https://api.cloudflare.com/client/v4/accounts/{cfg['account_id']}"
                  f"/storage/kv/namespaces/{cfg['kv_namespace_id']}/values/")
        for key in ("diag", "watermarks"):
            req = urllib.request.Request(prefix + key, headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=20) as response:
                payload = json.loads(response.read())
            result["worker_" + key] = len(payload) if key == "watermarks" else payload
    print(json.dumps(result, ensure_ascii=False, indent=2))
    assert (result["repositories"], result["formal_repositories"], result["honor_repositories"]) == (72, 60, 12), "repository count changed"
    assert result["daily_cap"] > 0 or (
        result["daily_cap"] == 0 and result["dispatch_capacity"]["remaining"] is None
    ), "invalid daily cap"
    if args.screening:
        assert result["automatic_repositories"] == 60, "active repository count changed"
        assert result["screening_probe"]["usable"] is not None, "OpenJev screening probe failed"
        assert all(probe.get("usable") is not None for probe in result["intent_screening_probes"].values()), "intent screening service unavailable"
        assert all(probe.get("usable") is not None for probe in result["policy_screening_probes"].values()), "policy screening service unavailable"
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
