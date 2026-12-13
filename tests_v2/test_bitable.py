"""多维表格同步：行拼装、字段转换、upsert 差分。

这张表是"我们所有 PR 的台账"——用户在飞书里看质量用的，所以：
不删记录（关闭的 PR 留着）、键是 repo#number（重跑不重复）、
GitHub 拉挂了行也要产出（本地增强列可以为空）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import importlib.util  # noqa: E402

from scout_v2 import feishu_bitable as fb  # noqa: E402

_SPEC = importlib.util.spec_from_file_location(
    "monitor_prs", Path(__file__).resolve().parents[1] / "scripts" / "monitor_prs.py")
mp = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mp)


def _row(**kw):
    base = {"repo": "docker/compose", "number": 14450, "title": "fix: thing",
            "state": "merged", "url": "https://github.com/docker/compose/pull/14450",
            "created_at": "2026-11-02T05:50:07Z",
            "updated_at": "2026-11-04T09:00:00Z",
            "closed_at": "2026-11-03T12:00:00Z"}
    base.update(kw)
    return base


class TestBuildRows:
    def _setup_state(self, root):
        (root / "state").mkdir(parents=True, exist_ok=True)
        (root / "state" / "pr_watch.jsonl").write_text(
            json.dumps({"repo": "docker/compose", "number": "14450",
                        "action": "address_review", "reason": "review from ndeloof"}) + "\n",
            encoding="utf-8")
        (root / "state" / "pr_replies.json").write_text(json.dumps({
            "docker/compose#14450": {"status": "sent",
                                     "sent_body": "done",
                                     "fix_state": "pushed",
                                     "fix_test_result": "go test rc=0"}}),
            encoding="utf-8")

    def test_merges_local_state(self, tmp_path, monkeypatch):
        self._setup_state(tmp_path)
        monkeypatch.setattr(mp, "all_my_prs", lambda limit=100: [_row()])
        rows = mp.build_pr_rows(tmp_path)
        assert len(rows) == 1
        r = rows[0]
        assert not {"action", "reply_status", "fix_state", "note"} & r.keys()
        assert r["state"] == "merged"

    def test_rows_survive_when_github_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mp, "all_my_prs", lambda limit=100: [])
        assert mp.build_pr_rows(tmp_path) == []

    def test_pr_discovery_time_uses_first_seen_of_linked_issue(self, tmp_path, monkeypatch):
        from scout_v2.state_store import ClaimLedger

        ledger = ClaimLedger(tmp_path / "state/scout_v2.sqlite3")
        row = _row()
        assert ledger.reserve_publication("Asia/Shanghai", 5, "job", row["repo"],
                                          "xixi-box:fix/issue-11-abcdef0-ab123456", "xixi-box/oss-scout")
        ledger.finish_publication("job", day="2026-11-02", url=row["url"])
        ledger.close()
        (tmp_path / "state/seen.json").write_text(json.dumps({
            "Docker/Compose#11": {"first_seen": "2026-11-01T05:50:07Z"}
        }))
        monkeypatch.setattr(mp, "all_my_prs", lambda: [row])
        record, = mp.build_pr_rows(tmp_path)
        assert record["discovered_at"] == "2026-11-01T05:50:07Z"
        assert fb.row_to_fields(record)["发现时间"] == fb.row_to_fields(record)["创建时间"] - 86400000

    def test_state_files_missing_is_fine(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mp, "all_my_prs", lambda limit=100: [_row()])
        rows = mp.build_pr_rows(tmp_path)
        assert rows[0]["state"] == "merged"
        assert "reply_status" not in rows[0]

class TestRowToFields:
    def test_pr_columns_and_link(self):
        assert fb.row_to_fields(_row()) == {"键": [{
            "type": "url", "text": "docker/compose#14450",
            "link": "https://github.com/docker/compose/pull/14450",
        }], "标题": "fix: thing", "PR 状态": "merged", "发现时间": None, "创建时间": 1793598607000}
        assert fb.repo_row_to_fields({"repo": "a/b"})["键"][0]["link"] == "https://github.com/a/b"
        assert fb.cand_row_to_fields({"key": "a/b#9"})["键"][0]["link"] == "https://github.com/a/b/issues/9"


    def test_single_select_migration_and_unchanged_options(self, monkeypatch):
        spec = next(f for f in fb.PR_FIELDS if f["field_name"] == "PR 状态")
        field = {"field_id": "fld1", "field_name": spec["field_name"], "type": 1}
        updates = []

        def request(method, url, payload=None, token=None):
            if method == "GET":
                return {"code": 0, "data": {"items": [field]}}
            assert method == "PUT" and url.endswith("/fld1")
            updates.append(payload)
            field.update(payload)
            return {"code": 0}

        monkeypatch.setattr(fb.feishu_app, "tenant_token", lambda: "tok")
        monkeypatch.setattr(fb.feishu_app, "_request", request)
        fb.ensure_columns("base", "table", [spec])
        fb.ensure_columns("base", "table", [spec])
        assert updates == [spec]
        options = spec["property"]["options"]
        assert len({o["color"] for o in options}) == 3

    def test_merged_pr_field_migrates_in_place_once(self, monkeypatch):
        spec = fb.MERGED_PR_FIELD
        field = {"field_id": "fld-merged", "field_name": spec["field_name"], "type": 1}
        changes = []

        def request(method, url, payload=None, token=None):
            if method == "GET":
                return {"code": 0, "data": {"items": [field]}}
            assert method == "PUT" and url.endswith("/fields/fld-merged")
            changes.append(payload)
            field.update(payload)
            return {"code": 0}

        monkeypatch.setattr(fb.feishu_app, "tenant_token", lambda: "tok")
        monkeypatch.setattr(fb.feishu_app, "_request", request)
        fb.ensure_columns("base", "table", [spec])
        fb.ensure_columns("base", "table", [spec])
        assert changes == [spec]
        assert spec in fb.REPO_FIELDS
        assert fb.repo_row_to_fields({"repo": "a/b", "merged_by_us": 12})["已合并 PR"] == 12

    def test_coarse_rejection_does_not_claim_fine_screen_ran(self):
        fields = fb.scan_row_to_fields({"key": "a/b#9", "status": "blocked",
                                        "coarse_reason": "label", "fine_reason": "not screened"})
        assert fields["最终结果"] == "粗筛淘汰 · label"
        assert fields["粗筛结果"] == "label"
        assert fields["细筛结果"] == "未执行"
        assert set(fields) == {field["field_name"] for field in fb.SCAN_FIELDS}


@pytest.fixture()
def fake(monkeypatch):
    f = TestSyncDiff._Fake()
    monkeypatch.setattr(fb.feishu_app, "tenant_token", lambda: "tok")
    monkeypatch.setattr(fb.feishu_app, "_request", f.request)
    monkeypatch.setattr(fb.feishu_app, "app_configured", lambda: True)
    monkeypatch.setenv("FEISHU_BITABLE_APP_TOKEN", "app1")
    return f


class TestSyncDiff:
    def test_repo_weight_is_editable_and_flows_to_existing_candidates(self, tmp_path, fake):
        from scout_v2.repo_weights import repo_weights

        config = tmp_path / "configs"
        config.mkdir()
        (config / "repositories.yaml").write_text(
            "repositories:\n  a/b: {weight: 1}\n  c/d: {}\n", encoding="utf-8")
        queue = tmp_path / "queue"
        queue.mkdir()
        (queue / "candidates.json").write_text(json.dumps({
            "A/B#1": {"status": "staged"}, "c/d#2": {"status": "running"},
        }), encoding="utf-8")
        rows = mp.build_repo_rows(tmp_path)
        kwargs = dict(table_name=fb.REPO_TABLE_NAME, fields=fb.REPO_FIELDS,
                      to_fields=fb.repo_row_to_fields, binding_key="repo_table_id")
        assert fb.sync_table(tmp_path, rows, **kwargs)["created"] == 2
        assert [fake.records[k]["仓库权重"] for k in ("r1", "r2")] == [1, 0]

        # Feishu returns numeric fields as numeric strings on this list endpoint.
        fake.records["r1"]["仓库权重"] = "3.5"
        rows[0]["note"] = "changed independently"
        assert fb.sync_table(tmp_path, rows, **kwargs)["updated"] == 1
        assert fake.records["r1"]["仓库权重"] == "3.5"
        assert repo_weights(tmp_path) == {"a/b": 3.5, "c/d": 0}
        candidates = [fb.cand_row_to_fields(row) for row in mp.build_candidate_rows(tmp_path)]
        assert [row["仓库权重"] for row in candidates] == [3.5, 0]

        del fake.records["r1"]["仓库权重"]
        fb.sync_table(tmp_path, rows, **kwargs)
        assert fake.records["r1"]["仓库权重"] == repo_weights(tmp_path)["a/b"] == 1


    def test_repo_participation_can_pause_and_resume_only_formal_repositories(self, tmp_path, fake):
        from scout_v2.roster import monitored_repo, paused_repos, scans_issues

        formal = "redis/go-redis"
        rows = [{"repo": formal, "pool": "formal", "issue_scan": True},
                {"repo": "clickhouse/clickhouse", "pool": "honor", "issue_scan": False}]
        kwargs = dict(table_name=fb.REPO_TABLE_NAME, fields=fb.REPO_FIELDS,
                      to_fields=fb.repo_row_to_fields, binding_key="repo_table_id")
        fb.sync_table(tmp_path, rows, **kwargs)
        field = next(field for field in fb.REPO_FIELDS if field["field_name"] == fb.REPO_PARTICIPATION)
        assert field["type"] == 3
        assert fake.records["r1"][fb.REPO_PARTICIPATION] == fb.REPO_SCANNING

        fake.records["r1"][fb.REPO_PARTICIPATION] = fb.REPO_TRACK_ONLY
        fake.records["r2"][fb.REPO_PARTICIPATION] = fb.REPO_SCANNING
        assert fb.sync_table(tmp_path, rows, **kwargs)["updated"] == 1
        assert fake.records["r2"][fb.REPO_PARTICIPATION] == fb.REPO_TRACK_ONLY
        assert paused_repos(tmp_path) == {formal}
        assert monitored_repo(formal) and not scans_issues(formal.upper(), tmp_path)

        del fake.records["r1"][fb.REPO_PARTICIPATION]
        fb.sync_table(tmp_path, rows, **kwargs)
        assert fake.records["r1"][fb.REPO_PARTICIPATION] == fb.REPO_TRACK_ONLY
        fake.records["r1"][fb.REPO_PARTICIPATION] = fb.REPO_SCANNING
        assert fb.sync_table(tmp_path, rows, **kwargs)["updated"] == 0
        assert scans_issues(formal, tmp_path)
        assert paused_repos(tmp_path) == set()

    def test_candidate_weight_numeric_readback_does_not_rewrite_unchanged_row(self, tmp_path, fake):
        row = {"key": "a/b#1", "title": "Fix parser", "queue_state": "暂存", "repo_weight": 1}
        options = dict(table_name=fb.CAND_TABLE_NAME, fields=fb.CAND_FIELDS,
                       to_fields=fb.cand_row_to_fields, binding_key="cand_table_id")
        assert fb.sync_table(tmp_path, [row], **options)["created"] == 1
        fake.records["r1"]["仓库权重"] = "1"
        assert fb.sync_table(tmp_path, [row], **options)["updated"] == 0

    def test_explicit_complete_empty_snapshot_prunes_old_rows(self, tmp_path, fake):
        fake.records = {"r1": {"键": "a/b#1"}}
        out = fb.sync_table(tmp_path, [], table_name=fb.CAND_TABLE_NAME,
                            fields=fb.CAND_FIELDS, to_fields=fb.cand_row_to_fields,
                            binding_key="cand_table_id", allow_empty=True)
        assert out["pruned"] == 1
        assert fake.deleted == ["r1"]

    def test_scan_result_hyperlink_survives_readback_without_rewrite(self, fake, tmp_path):
        row = {"key": "a/b#1", "status": "queued", "pr_url": "https://github.com/a/b/pull/2"}
        kwargs = dict(table_name=fb.SCAN_TABLE_NAME, fields=fb.SCAN_FIELDS,
                      to_fields=fb.scan_row_to_fields, binding_key="scan_table_id")
        assert fb.sync_table(tmp_path, [row], **kwargs)["created"] == 1
        link = fake.records["r1"]["最终结果"][0]
        assert link == {"type": "url", "text": "已开 PR · a/b#2", "link": row["pr_url"]}
        fake.records["r1"]["最终结果"][0] = {**link, "extra": "returned by Feishu"}
        assert fb.sync_table(tmp_path, [row], **kwargs)["skipped"] == 1

    def test_scan_delta_skips_remote_listing_and_full_sync_corrects_remote_edits(self, fake, tmp_path, monkeypatch):
        cache = {}
        first = {"key": "a/b#1", "status": "staged"}
        second = {"key": "a/b#2", "status": "staged"}
        kwargs = dict(table_name=fb.SCAN_TABLE_NAME, fields=fb.SCAN_FIELDS,
                      to_fields=fb.scan_row_to_fields, binding_key="scan_table_id", record_cache=cache)
        reads = []
        record_pages = fb.record_pages

        def pages(*args):
            reads.append(args)
            return record_pages(*args)

        monkeypatch.setattr(fb, "record_pages", pages)
        assert fb.sync_table(tmp_path, [first], **kwargs)["created"] == 1
        first["status"] = "running"
        delta = fb.sync_table(tmp_path, [first, second], full_reconcile=False, **kwargs)
        assert delta["updated"] == delta["created"] == len(reads) == 1
        assert fb.sync_table(tmp_path, [first, second], full_reconcile=False, **kwargs)["skipped"] == 2
        assert len(reads) == 1
        fake.records["r2"]["最终结果"] = "manual edit"
        result = fb.sync_table(tmp_path, [first, second], **kwargs)
        assert result == {"created": 0, "updated": 1, "skipped": 1, "pruned": 0}
        assert len(reads) == 2

    def test_scan_delta_rereads_remote_after_lost_create_response(self, fake, tmp_path, monkeypatch):
        cache = {}
        kwargs = dict(table_name=fb.SCAN_TABLE_NAME, fields=fb.SCAN_FIELDS,
                      to_fields=fb.scan_row_to_fields, binding_key="scan_table_id",
                      record_cache=cache, allow_empty=True, full_reconcile=False)
        fb.sync_table(tmp_path, [], **kwargs)
        row = {"key": "a/b#1", "status": "staged"}

        def lose_reply(method, url, payload=None, token=None):
            reply = fake.request(method, url, payload, token)
            if url.endswith("records/batch_create"):
                raise TimeoutError("lost response after remote commit")
            return reply

        with monkeypatch.context() as patcher:
            patcher.setattr(fb.feishu_app, "_request", lose_reply)
            with pytest.raises(TimeoutError):
                fb.sync_table(tmp_path, [row], **kwargs)
        assert not cache
        assert fb.sync_table(tmp_path, [row], **kwargs)["skipped"] == 1
        assert fake.created == ["a/b#1"]

    def test_partial_scan_upsert_never_prunes_other_rows(self, fake, tmp_path):
        cache = {}
        first = {"key": "a/b#1", "status": "rejected"}
        second = {"key": "a/b#2", "status": "rejected"}
        kwargs = dict(table_name=fb.SCAN_TABLE_NAME, fields=fb.SCAN_FIELDS,
                      to_fields=fb.scan_row_to_fields, binding_key="scan_table_id", record_cache=cache)
        fb.sync_table(tmp_path, [first], **kwargs)
        out = fb.sync_table(tmp_path, [second], full_reconcile=False, partial=True, **kwargs)
        assert (out["created"], out["updated"], out["pruned"]) == (1, 0, 0)
        assert len(fake.records) == 2
        out = fb.sync_table(tmp_path, [{**second, "fine_reason": "new result"}],
                            full_reconcile=False, partial=True, **kwargs)
        assert (out["created"], out["updated"], out["pruned"]) == (0, 1, 0)
        assert len(fake.records) == 2

    def test_scan_retention_prunes_expired_rows_without_restoring_them_on_delta(self, fake, tmp_path):
        state = tmp_path / "state"
        state.mkdir(exist_ok=True)
        recent = "2026-12-12T12:00:00+08:00"
        expired = "2026-12-05T11:59:59+08:00"
        boundary = "2026-12-05T12:00:00+08:00"
        source = state / "seen.json"
        source.write_text(json.dumps({
            "a/b#1": {"first_seen": expired, "updated_at": recent},
            "a/b#2": {"first_seen": boundary},
            "a/b#3": {"first_seen": recent},
        }), encoding="utf-8")
        opts = dict(table_name=fb.SCAN_TABLE_NAME, fields=fb.SCAN_FIELDS,
                    to_fields=fb.scan_row_to_fields, binding_key="scan_table_id",
                    record_cache={}, allow_empty=True)
        assert fb.sync_table(tmp_path, mp.build_scan_rows(tmp_path), **opts)["created"] == 3

        cutoff = fb._timestamp(boundary)
        rows = mp.build_scan_rows(tmp_path, discovered_since_ms=cutoff)
        assert {r["key"] for r in rows} == {"a/b#2", "a/b#3"}
        assert fb.sync_table(tmp_path, rows, **opts)["pruned"] == 1

        delta = mp.build_scan_rows(tmp_path, only_keys={"a/b#1"}, discovered_since_ms=cutoff)
        assert delta == []
        assert fb.sync_table(tmp_path, delta, partial=True, full_reconcile=False, **opts)["pruned"] == 0
        assert len(fake.records) == 2
        assert "a/b#1" in json.loads(source.read_text(encoding="utf-8"))

    def test_unknown_empty_snapshot_keeps_old_rows(self, tmp_path, fake):
        fake.records = {"r1": {"键": "a/b#1"}}
        out = fb.sync_rows(tmp_path, [])
        assert out["pruned"] == 0
        assert fake.records

    def test_sync_preserves_other_table_bindings(self, tmp_path, fake):
        fb.save_binding(tmp_path, {"app_token": "app1", "repo_table_id": "repos"})
        fb.sync_rows(tmp_path, [_row()])
        assert fb.load_binding(tmp_path)["repo_table_id"] == "repos"

    def test_changing_base_does_not_reuse_old_table_ids(self, tmp_path, fake):
        fb.save_binding(tmp_path, {"app_token": "old", "pr_table_id": "old_table"})
        fb.sync_rows(tmp_path, [_row()])
        assert fb.load_binding(tmp_path)["pr_table_id"] == "tbl1"

    class _Fake:
        """按操作记账的假飞书 API。"""

        def __init__(self):
            self.records = {}
            self.created = []
            self.updated = []
            self.deleted = []

        def request(self, method, url, payload=None, token=None):
            if "/tables?" in url:
                return {"code": 0, "data": {"items": [
                    {"table_id": "tbl1", "name": fb.TABLE_NAME}]}}
            if url.endswith("/tables"):
                return {"code": 0, "data": {"table_id": "tbl1"}}
            if "/fields?page_size=" in url:
                # ensure_columns 的字段列表：PR 表已有所需字段
                names = {"键", "仓库", "PR号", "标题", "状态", "最近动作",
                         "回复状态", "修改状态", "创建时间", "最近活动",
                         "关闭时间", "链接", "备注"}
                items = [{"field_name": n} for n in names]
                return {"code": 0, "data": {"items": items}}
            if url.endswith("/fields") and method == "POST":
                return {"code": 0}
            if "/records?page_size=" in url:
                items = [{"record_id": rid, "fields": fs}
                         for rid, fs in self.records.items()]
                return {"code": 0, "data": {"items": items, "has_more": False}}
            if url.endswith("records/batch_create"):
                created = []
                for rec in payload["records"]:
                    rid = f"r{len(self.records)+1}"
                    self.records[rid] = rec["fields"]
                    self.created.append(fb._key_label(rec["fields"]["键"]))
                    created.append({"record_id": rid, "fields": {"键": {"text": self.created[-1]}}})
                return {"code": 0, "data": {"records": created}}
            if url.endswith("records/batch_update"):
                for rec in payload["records"]:
                    self.records[rec["record_id"]].update(rec["fields"])
                    self.updated.append(rec["record_id"])
                return {"code": 0}
            if url.endswith("records/batch_delete"):
                for rid in payload["records"]:
                    self.deleted.append(rid)
                    self.records.pop(rid, None)
                return {"code": 0}
            raise AssertionError(f"unexpected url {url}")

    def test_first_sync_creates(self, fake, tmp_path):
        out = fb.sync_rows(tmp_path, [_row(), _row(repo="a/b", number=2)])
        assert out["created"] == 2 and out["updated"] == 0
        assert fake.created == ["docker/compose#14450", "a/b#2"]

    def test_second_sync_skips_unchanged(self, fake, tmp_path):
        rows = [_row()]
        fb.sync_rows(tmp_path, rows)
        out = fb.sync_rows(tmp_path, rows)
        assert out["skipped"] == 1 and out["created"] == 0

    def test_changed_row_updates_not_creates(self, fake, tmp_path):
        fake.records = {"r1": {"键": "docker/compose#14450", "状态": "open"}}
        out = fb.sync_rows(tmp_path, [_row(state="merged")])
        assert out["updated"] == 1 and out["created"] == 0
        assert fake.records["r1"]["键"] == fb.row_to_fields(_row())["键"]
        assert fb.sync_rows(tmp_path, [_row()])["skipped"] == 1

    def test_multiple_rows_only_changed_record_is_written_and_remote_edit_is_reconciled(self, fake, tmp_path):
        rows = [_row(state="open"), _row(repo="example/backend", number=2)]
        fb.sync_rows(tmp_path, rows)
        fake.created.clear()
        changed = [_row(state="merged"), rows[1]]
        result = fb.sync_rows(tmp_path, changed)
        assert result["updated"] == 1 and result["skipped"] == 1
        assert fake.updated == ["r1"] and fake.created == [] and fake.deleted == []
        fake.updated.clear()
        fake.records["r1"]["标题"] = "manually overwritten"
        assert fb.sync_rows(tmp_path, changed)["updated"] == 1
        assert fake.updated == ["r1"]

    def test_binding_is_cached(self, fake, tmp_path):
        """table_id 按表名各存一份（base 里有多张表，互相不覆盖）。"""
        fb.sync_rows(tmp_path, [_row()])
        binding = json.loads((tmp_path / "state" / "feishu_bitable.json")
                             .read_text(encoding="utf-8"))
        assert binding["app_token"] == "app1"
        assert binding["pr_table_id"] == "tbl1"

    def test_closed_rows_are_kept_never_deleted(self, fake, tmp_path):
        fb.sync_rows(tmp_path, [_row(state="open")])
        fb.sync_rows(tmp_path, [_row(state="closed")])
        assert len(fake.records) == 1
        assert fake.records["r1"] == fb.row_to_fields(_row(state="closed"))


class TestLedgerScope:
    """台账口径：closed 未合并 / 自有仓库 / optica 不进表，进了的也要删掉。"""

    def test_unmerged_closed_excluded(self, monkeypatch):
        monkeypatch.setattr(mp, "all_my_prs", lambda limit=100: [
            _row(state="closed"), _row(state="merged"), _row(state="open")])
        rows = mp.build_pr_rows(Path("."))
        assert {r["state"] for r in rows} == {"merged", "open"}

    def test_own_repos_excluded(self, monkeypatch):
        monkeypatch.setattr(mp, "all_my_prs", lambda limit=100: [
            _row(repo="xixi-box/safedock", number=1),
            _row(repo="wangshun-china/interview-web", number=1),
            _row(repo="docker/compose", number=9)])
        rows = mp.build_pr_rows(Path("."))
        assert [r["repo"] for r in rows] == ["docker/compose"]

    def test_optica_excluded(self, monkeypatch):
        monkeypatch.setattr(mp, "all_my_prs", lambda limit=100: [
            _row(repo="Deep-Optica/SkillsMaster", number=3),
            _row(repo="wxyu-deep-optica/skill-vdr", number=4),
            _row(repo="qdrant/qdrant", number=5)])
        assert [r["repo"] for r in mp.build_pr_rows(Path("."))] == ["qdrant/qdrant"]

    def test_sync_prunes_out_of_scope_records(self, fake, tmp_path):
        # 直灌一条口径外的（模拟"口径收紧之前已经进了表"的历史记录）
        def keys_in_table():
            return {fb._key_label(fs.get("键")) for fs in fake.records.values()}

        fb.sync_rows(tmp_path, [_row(repo="xixi-box/safedock", number=1,
                                     state="merged")])
        assert "xixi-box/safedock#1" in keys_in_table()
        out = fb.sync_rows(tmp_path, [_row(repo="qdrant/qdrant", number=5,
                                           state="merged")])
        assert out["pruned"] == 1
        assert "xixi-box/safedock#1" not in keys_in_table()
        assert "qdrant/qdrant#5" in keys_in_table()

    def test_empty_rows_never_prunes(self, fake, tmp_path):
        """GitHub 全挂时 rows 为空——那不是"全删"的信号。"""
        fb.sync_rows(tmp_path, [_row()])
        out = fb.sync_rows(tmp_path, [])
        assert out.get("pruned", 0) == 0
        assert len(fake.records) == 1


class TestCandidateRows:
    def _entry(self, status, updated="2026-11-05T01:00:00"):
        return {"id": "a/b#9", "repo": "a/b", "number": 9, "title": "t",
                "lane": "open", "status": status, "updated_at": updated,
                "discovered_at": "2026-11-01T00:00:00",
                "ai_verdict": {"usable": True, "reason": ""}, "blockers": []}

    def test_candidate_table_tracks_real_actions_start(self, tmp_path):
        (tmp_path / "queue").mkdir()
        (tmp_path / "queue" / "candidates.json").write_text(json.dumps({
            "a/b#1": self._entry("staged"),
            "a/b#2": self._entry("pr_open"),
            "a/b#3": self._entry("aborted_stale"),
            "a/b#4": self._entry("needs_maintainer_confirm"),
            "a/b#5": self._entry("queued"),
            "a/b#6": dict(self._entry("staged"), discovered_at=None,
                          staged_at="2026-11-05T04:00:00+08:00"),
            "a/b#7": self._entry("running"),
            "A/B#8": self._entry("running"),
        }), encoding="utf-8")
        rows = mp.build_candidate_rows(tmp_path, running_keys={"a/b#8"})
        fields = {r["key"]: fb.cand_row_to_fields(r) for r in rows}
        assert {k: f["处理状态"] for k, f in fields.items()} == {
            "a/b#1": "暂存", "a/b#6": "暂存",
            "a/b#7": "状态核查中", "A/B#8": "执行中",
        }
        assert fields["a/b#6"]["入队时间"] == fb._timestamp("2026-11-05T04:00:00+08:00")

    def test_scan_rows_carry_queue_state(self, tmp_path, monkeypatch):
        (tmp_path / "state").mkdir()
        (tmp_path / "state" / "seen.json").write_text(
            json.dumps({"a/b#9": {"first_seen": "2026-11-05T01:00:00",
                                  "status": "queued"}}), encoding="utf-8")
        (tmp_path / "queue").mkdir()
        (tmp_path / "queue" / "candidates.json").write_text(json.dumps({
            "a/b#9": self._entry("pr_open")}), encoding="utf-8")
        rows = mp.build_scan_rows(tmp_path)
        assert rows[0]["queue_state"] == "已解决"



def test_scan_preserves_screen_results_and_shows_later_abort(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "queue").mkdir()
    keys = ["a/b#1", "a/b#2"]
    (tmp_path / "state/seen.json").write_text(json.dumps({
        key: {"status": "queued", "fine_reason": "OpenJev 0.99"} for key in keys
    }), encoding="utf-8")
    (tmp_path / "queue/candidates.json").write_text(json.dumps({
        keys[0]: {"status": "aborted_competed", "abort_reason": "已有修复 PR · a/b#3"},
        keys[1]: {"status": "aborted_competed"},
    }), encoding="utf-8")
    (tmp_path / "state/worklog.jsonl").write_text(json.dumps({
        "action": "pipeline_abort", "target": keys[1], "result": "competed: hits=['a/b#4']",
    }) + "\n", encoding="utf-8")

    rows = [fb.scan_row_to_fields(row) for row in mp.build_scan_rows(tmp_path)]
    assert rows[0]["最终结果"] == "粗筛淘汰 · 已有修复 PR · a/b#3"
    assert rows[1]["最终结果"].startswith("粗筛淘汰")
    assert "a/b#4" in rows[1]["最终结果"]
    assert rows[0]["粗筛结果"] == "已有修复 PR · a/b#3"
    assert all(row["细筛结果"] == "OpenJev 0.99" for row in rows)



def test_scan_outcomes_follow_candidate_and_publication_state(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "queue").mkdir()
    entries = {
        "a/b#1": {"status": "staged"},
        "a/b#2": {"status": "staged"},
        "a/b#3": {"status": "running"},
        "a/b#4": {"status": "running"},
        "a/b#5": {"status": "aborted_no_evidence", "abort_reason": "缺少复现证据"},
        "a/b#6": {"status": "needs_cla", "abort_reason": "人工签署"},
        "a/b#7": {"status": "pr_open", "pr_url": "https://github.com/a/b/pull/17"},
        "a/b#8": {"status": "escalated", "abort_reason": "控制器重启"},
    }
    (tmp_path / "state/seen.json").write_text(json.dumps({
        key: {"status": "queued", "fine_reason": "OpenJev 0.99"}
        for key in [*entries, "a/b#9"]
    }), encoding="utf-8")
    (tmp_path / "queue/candidates.json").write_text(json.dumps(entries), encoding="utf-8")
    rows = mp.build_scan_rows(tmp_path, {"a/b#3"}, {"a/b#8": "https://github.com/a/b/pull/18"})
    fields = {row["key"]: fb.scan_row_to_fields(row) for row in rows}
    assert [fields[f"a/b#{i}"]["最终结果"] for i in (1, 2, 3, 4, 5, 6, 9)] == [
        "暂存", "暂存", "执行中", "状态核查中", "修复失败 · 缺少复现证据",
        "粗筛淘汰 · 人工签署", None,
    ]
    assert fields["a/b#7"]["最终结果"][0]["link"] == "https://github.com/a/b/pull/17"
    assert fields["a/b#8"]["最终结果"][0]["link"] == "https://github.com/a/b/pull/18"
    assert fields["a/b#6"]["粗筛结果"] == "人工签署"
    assert all(row["细筛结果"] == "OpenJev 0.99" for row in fields.values())


def test_scan_worklog_cursor_reuses_entries_and_retries_partial_line(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "seen.json").write_text(json.dumps({"a/b#1": {"first_seen": "2026-11-16T00:00:00Z"}}))
    worklog = state / "worklog.jsonl"
    event = {"action": "pipeline_coarse_screen", "target": "a/b#1", "ts": "2026-11-16T01:00:00Z"}
    first_line = json.dumps(event) + "\n"
    newer = json.dumps({**event, "ts": "2026-11-16T02:00:00Z"})
    worklog.write_bytes(first_line.encode() + newer[:20].encode())
    cursor = {}
    first = mp.build_scan_rows(tmp_path, strict=True, worklog_cache=cursor)
    assert cursor["offset"] == len(first_line)
    with worklog.open("ab") as stream:
        stream.write((newer[20:] + "\n").encode())
    updated = mp.build_scan_rows(tmp_path, strict=True, worklog_cache=cursor)
    assert updated == mp.build_scan_rows(tmp_path, strict=True)
    assert updated != first
    worklog.write_bytes(b"")
    assert mp.build_scan_rows(tmp_path, strict=True, worklog_cache=cursor) == mp.build_scan_rows(tmp_path, strict=True)


def test_scan_update_time_includes_linked_pr_followup(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "queue").mkdir()
    key = "a/b#1"
    (tmp_path / "state/seen.json").write_text(json.dumps({
        key: {"first_seen": "2026-11-05T06:00:00+08:00", "status": "queued"}}))
    (tmp_path / "queue/candidates.json").write_text("{}")
    (tmp_path / "state/worklog.jsonl").write_text(json.dumps({
        "action": "dashboard_pr_fix_result", "target": "a/b#20",
        "ts": "2026-11-08T14:30:00+08:00", "result": "pushed=True"}) + "\n")
    row, = mp.build_scan_rows(tmp_path, published={key: "https://github.com/a/b/pull/20"})
    fields = fb.scan_row_to_fields(row)
    assert fields["更新时间"] == fb._timestamp("2026-11-08T14:30:00+08:00")
    assert fields["最终结果"][0]["text"] == "已开 PR · a/b#20"
def test_feishu_model_settings_migrates_and_applies_two_provider_rows(tmp_path, monkeypatch):
    import io
    from threading import Lock
    from scout_v2 import feishu_models as fm
    from scout_v2.console_models import public_models, read_models, repair_model_selector, write_models
    from scout_v2.workers.issue_scorer import GoClient, load_scorer_config
    from scout_v2.workers.openjev import OpenJevClient

    write_models(tmp_path, {"repair_model": "opencode-go/repair", "reply_model": "reply", "pr_comment_trigger": "off",
                           "codiv_model": "openjev-latest", "codiv_base": "https://api.codiv.ai",
                           "codiv_key": "old-codiv-test", "opencode_key": "old-opencode-test"})
    records = {
        "Codiv 细筛模型": {"record_id": "old", "fields": {"修改为": "openjev-0.1"}},
        "Codiv API 密钥": {"record_id": "old-key", "fields": {}},
    }
    binding = {"app_token": "baseExample", "model_table_id": "tblExample"}
    requests, rotated = [], []
    monkeypatch.setattr(fm.fb, "configured", lambda _: True)
    monkeypatch.setattr(fm.fb, "_binding_app_token", lambda _: "baseExample")
    monkeypatch.setattr(fm.fb, "load_binding", lambda _: binding)
    monkeypatch.setattr(fm.fb, "save_binding", lambda _, values: binding.update(values))
    monkeypatch.setattr(fm.fb, "ensure_columns", lambda *args: None)
    monkeypatch.setattr(fm.fb, "load_records", lambda *args: records.copy())
    monkeypatch.setattr(fm.feishu_app, "tenant_token", lambda: "token")
    monkeypatch.setattr(fm, "rotate_opencode_key", lambda _, key: rotated.append(key))

    def request(method, url, payload, *, token):
        requests.append((method, url))
        if url.endswith("batch_create"):
            for row in payload["records"]:
                key = row["fields"]["键"]
                records[key] = {"record_id": key, "fields": row["fields"]}
        elif url.endswith("batch_update"):
            for row in payload["records"]:
                records[row["record_id"]]["fields"].update(row["fields"])
        elif url.endswith("batch_delete"):
            for key, row in list(records.items()):
                if row["record_id"] in payload["records"]:
                    del records[key]
        if url.endswith("fields?page_size=100"):
            return {"code": 0, "data": {"items": [
                {"field_name": "PR 评论触发", "field_id": "old-comment-switch"},
                {"field_name": "回复模型", "field_id": "old-reply-model"}]}}
        return {"code": 0, "data": {"items": []}}

    monkeypatch.setattr(fm.feishu_app, "_request", request)
    lock = Lock()
    assert fm.sync_model_settings(tmp_path, lock).endswith("?table=tblExample")
    assert set(records) == {"运行设置", "OpenCode", "Codex", "Codiv"}
    assert binding["model_table_layout"] == fm.MODEL_TABLE_LAYOUT
    settings = records["运行设置"]["fields"]
    assert settings["运行模式"] == "串行 · 每日额度"
    assert settings["最大并行任务数"] == 5
    settings.update({"运行模式": "并行 · 不限每日额度", "最大并行任务数": 8})
    fm.sync_model_settings(tmp_path, lock)
    assert read_models(tmp_path)["dispatch_mode"] == "parallel"
    assert read_models(tmp_path)["max_parallel_tasks"] == "8"
    settings["最大并行任务数"] = 2.5
    fm.sync_model_settings(tmp_path, lock)
    assert "正整数" in settings["应用状态"] or "整数" in settings["应用状态"]
    assert read_models(tmp_path)["max_parallel_tasks"] == "8"
    assert any(method == "DELETE" and url.endswith("/old-comment-switch") for method, url in requests)
    assert any(method == "DELETE" and url.endswith("/old-reply-model") for method, url in requests)
    opencode, codiv = (records[label]["fields"] for label in ("OpenCode", "Codiv"))
    assert opencode["OpenCode 服务商"] == "OpenCode Go"
    assert opencode["OpenAI Base URL"] == "https://api.openai.com/v1"
    assert opencode["OpenAI 模型名"] == "gpt-6.2-sol"
    assert opencode["OpenAI 思考强度"] == "medium"
    assert codiv["模型名"] == "openjev-0.1"
    assert codiv["API 密钥"] == "old-codiv-test"
    assert opencode["API 密钥"] == "old-opencode-test"
    assert opencode["Base URL"] == "https://opencode.ai/zen/go/v1"
    assert "old-codiv-test" not in str(public_models(tmp_path))
    assert "old-opencode-test" not in str(public_models(tmp_path))
    count = len(requests)
    fm.sync_model_settings(tmp_path, lock)
    assert len(requests) == count
    existing_values = read_models(tmp_path)
    existing_values["_feishu_row_values"].pop("opencode_base")
    write_models(tmp_path, existing_values)
    del opencode["Base URL"]
    fm.sync_model_settings(tmp_path, lock)
    assert opencode["Base URL"] == "https://opencode.ai/zen/go/v1"
    assert opencode["应用状态"] == "已同步"
    assert records["运行设置"]["fields"]["修复工具"] == "OpenCode"
    running = records["运行设置"]["fields"]
    assert running["候选池大小"] == 10
    assert running["每日 PR 额度"] == 5
    # Feishu can return number fields as strings. Neither an unchanged cell nor
    # a newly accepted edit should be written back just to change its type.
    running.update({"候选池大小": "50", "每日 PR 额度": "5"})
    fm.sync_model_settings(tmp_path, lock)
    assert read_models(tmp_path)["candidate_pool_size"] == "50"
    running["候选池大小"] = "50"
    count = len(requests)
    fm.sync_model_settings(tmp_path, lock)
    assert len(requests) == count
    running["候选池大小"] = "100"
    fm.sync_model_settings(tmp_path, lock)
    assert read_models(tmp_path)["candidate_pool_size"] == "100"
    assert len(requests) == count
    running.update({"候选池大小": 12.0, "每日 PR 额度": 7})
    fm.sync_model_settings(tmp_path, lock)
    assert read_models(tmp_path)["candidate_pool_size"] == "12"
    assert read_models(tmp_path)["daily_pr_quota"] == "7"
    running.update({"候选池大小": 0, "每日 PR 额度": 1.5})
    fm.sync_model_settings(tmp_path, lock)
    assert read_models(tmp_path)["candidate_pool_size"] == "12"
    assert read_models(tmp_path)["daily_pr_quota"] == "7"
    assert "候选池大小：" in running["应用状态"]
    assert "每日 PR 额度：" in running["应用状态"]
    running.update({"候选池大小": 10, "每日 PR 额度": 5})
    assert "PR 评论触发" not in running
    assert "回复模型" not in opencode
    assert "pr_comment_trigger" not in read_models(tmp_path)
    assert "待登录" in records["Codex"]["fields"]["应用状态"]
    records["运行设置"]["fields"]["修复工具"] = "Codex"
    records["Codex"]["fields"].update({"模型名": "example-codex-model", "思考强度": "high"})
    fm.sync_model_settings(tmp_path, lock)
    assert read_models(tmp_path).get("repair_agent", "opencode") == "opencode"
    assert "待登录" in records["运行设置"]["fields"]["应用状态"]
    from scout_v2.codex_auth import install_auth
    install_auth(tmp_path, {"tokens": {"access_token": "access", "refresh_token": "refresh"}})
    fm.sync_model_settings(tmp_path, lock)
    assert read_models(tmp_path)["repair_agent"] == "codex"
    assert repair_model_selector(tmp_path) == "example-codex-model#high"
    assert "已登录" in records["Codex"]["fields"]["应用状态"]
    records["运行设置"]["fields"]["修复工具"] = "OpenCode"
    fm.sync_model_settings(tmp_path, lock)
    assert read_models(tmp_path)["codex_model"] == "example-codex-model"

    direct_base = "https://opencode.ai/inference/go/openai/v1"
    opencode.update({"API 密钥": "new-opencode-test", "思考强度": "high",
                     "Base URL": [{"type": "url", "text": "OpenCode Go", "link": direct_base + "/"}]})
    codiv.update({"API 密钥": "new-codiv-test", "思考预算 (tokens)": "512",
                  "Base URL": "https://example.test"})
    fm.sync_model_settings(tmp_path, lock)
    assert rotated == ["new-opencode-test"]
    assert repair_model_selector(tmp_path) == "opencode-go/repair#high"
    cfg = load_scorer_config(tmp_path)
    assert cfg["base_url"] == opencode["Base URL"] == direct_base
    def direct_request(request, **kwargs):
        if request.full_url == direct_base + "/models":
            return io.BytesIO(b'{"data":[{"id":"reply"}]}')
        assert request.full_url == direct_base + "/chat/completions"
        return io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')

    monkeypatch.setattr("scout_v2.workers.issue_scorer.urllib.request.urlopen", direct_request)
    client = GoClient(key=cfg["api_key"], model=cfg["model"], base_url=cfg["base_url"])
    assert client.list_models() == ["reply"]
    assert client.chat("test") == (True, "ok")
    opencode["Base URL"] = "https://opencode.ai.example.test/v1"
    fm.sync_model_settings(tmp_path, lock)
    assert load_scorer_config(tmp_path)["base_url"] == direct_base
    assert opencode["应用状态"].startswith("Base URL：")
    assert codiv["应用状态"].startswith("Base URL：")
    assert OpenJevClient(tmp_path).base == "https://api.codiv.ai"
    assert OpenJevClient(tmp_path).key == "new-codiv-test"

    def score(request, **kwargs):
        assert json.loads(request.data)["think"] == 512
        return io.BytesIO(b'{"answers":{"eligible":{"noul":0.8}}}')

    monkeypatch.setattr("scout_v2.workers.openjev.urllib.request.urlopen", score)
    assert OpenJevClient(tmp_path).score_issue({})["usable"]
    codiv["Base URL"] = [{"type": "url", "text": "Codiv API", "link": "https://api.codiv.ai/"}]
    fm.sync_model_settings(tmp_path, lock)
    assert codiv["应用状态"] == "已同步"
    write_models(tmp_path, {**read_models(tmp_path), "codiv_model": "openjev-latest"})
    fm.sync_model_settings(tmp_path, lock)
    assert codiv["模型名"] == "openjev-latest"


def test_feishu_openai_pending_keeps_codex_then_switches(tmp_path, monkeypatch):
    from threading import Lock
    from scout_v2 import console_models as cm, feishu_models as fm
    from scout_v2.codex_auth import install_auth

    cm.write_models(tmp_path, {"repair_agent": "opencode", "codex_model": "gpt-6.1-sol",
                               "codex_variant": "medium"})
    install_auth(tmp_path, {"tokens": {"access_token": "fixture", "refresh_token": "fixture"}})
    records = {row: {"record_id": row, "fields": {}} for row in fm.PROVIDERS}
    settings = records["运行设置"]["fields"]
    settings["修复工具"] = "OpenCode"
    records["Codex"]["fields"].update({"模型名": "gpt-6.1-sol", "思考强度": "medium"})
    profile = records["OpenCode"]["fields"]
    profile.update({"模型名": "opencode-go/example", "OpenCode 服务商": "OpenAI API",
                    "OpenAI API 密钥": "fixture-key"})
    binding = {"app_token": "base", "model_table_id": "table", "model_table_layout": fm.MODEL_TABLE_LAYOUT,
               "model_table_name": fm.TABLE}
    monkeypatch.setattr(fm.fb, "configured", lambda _: True)
    monkeypatch.setattr(fm.fb, "_binding_app_token", lambda _: "base")
    monkeypatch.setattr(fm.fb, "load_binding", lambda _: binding)
    monkeypatch.setattr(fm.fb, "load_records", lambda *args: records)

    def write_rows(url, method, path, payload):
        for row in payload["records"]:
            records[row["record_id"]]["fields"].update(row["fields"])
        return {}

    monkeypatch.setattr(fm, "_table_request", write_rows)
    lock = Lock()
    for status in ("OpenAI 配置校验中", "OpenAI 校验失败 · HTTP 401", ""):
        monkeypatch.setattr(fm, "advance_openai_validation", lambda *args: status)
        fm.sync_model_settings(tmp_path, lock)
        assert settings["修复工具"] == "OpenCode"
        if status:
            assert status in profile["应用状态"] and "Codex" in settings["应用状态"]
            assert cm.repair_settings(tmp_path) == ("codex", "gpt-6.1-sol#medium")
        else:
            assert profile["应用状态"] == settings["应用状态"] == "已同步"
            assert cm.repair_settings(tmp_path) == ("opencode", "openai/gpt-6.2-sol#medium")


def test_candidate_and_scan_tables_show_preparation_consistently(tmp_path):
    (tmp_path / "queue").mkdir()
    (tmp_path / "state").mkdir()
    q = {"a/b#1": {"status": "staged", "direct_start_reserved_at": "2026-11-17T21:12:15+08:00"},
         "a/b#2": {"status": "staged"}}
    (tmp_path / "queue/candidates.json").write_text(json.dumps(q))
    (tmp_path / "state/seen.json").write_text(json.dumps({key: {"status": "queued"} for key in q}))
    assert {r["key"]: r["queue_state"] for r in mp.build_candidate_rows(tmp_path)} == {"a/b#1": "准备中", "a/b#2": "暂存"}
    assert {r["key"]: r["final_result"] for r in mp.build_scan_rows(tmp_path)} == {"a/b#1": "准备中", "a/b#2": "暂存"}


def test_binding_is_not_rewritten_when_table_ids_are_unchanged(tmp_path, monkeypatch):
    from scout_v2 import state_store
    fb.save_binding(tmp_path, {"app_token": "base", "cand_table_id": "tbl1"})
    def unexpected(*args, **kwargs):
        raise AssertionError("unchanged binding must not fsync")
    monkeypatch.setattr(state_store, "atomic_json_write", unexpected)
    fb.save_binding(tmp_path, {"app_token": "base", "cand_table_id": "tbl1"})
