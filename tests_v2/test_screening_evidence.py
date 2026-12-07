"""Early policy/dependency screening using the two real Nov 15 failures."""
import base64
import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dashboard import data
from scout_v2 import screening_evidence as evidence
from scout_v2.workers.openjev import OpenJevClient


CASES = json.loads((Path(__file__).parent / "fixtures/nov15_screening_cases.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    evidence._CACHE.clear()
    monkeypatch.setenv("OSSCOUT_DASHBOARD_ROOT", str(tmp_path))
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")
    yield
    evidence._CACHE.clear()


def item(name):
    fixture = CASES[name]
    return {"repo": fixture["repo"], "number": fixture["number"], "title": fixture["title"],
            "body_excerpt": fixture["body"], "reporter": fixture["reporter"],
            "reporter_association": fixture["author_association"], "reporter_type": fixture["reporter_type"],
            "issue_comments": copy.deepcopy(fixture["comments"]), "labels": []}


def policy_reads(monkeypatch, repo, *, security=None, contributing="Keep changes focused.", merged=False):
    calls = []

    def get(path, *, optional=False):
        calls.append(path)
        if path == f"repos/{repo}":
            return {"default_branch": "main"}
        if path == f"repos/{repo}/commits/main":
            return {"sha": "a" * 40}
        if path.startswith(f"repos/{repo}/contents/"):
            filename = path.split("/contents/", 1)[1].split("?", 1)[0]
            content = {"SECURITY.md": security, "CONTRIBUTING.md": contributing}.get(filename)
            if content is not None:
                raw = content.encode()
                return {"type": "file", "encoding": "base64", "sha": "b" * 40,
                        "size": len(raw), "content": base64.b64encode(raw).decode()}
        if path.lower() == f"repos/{repo.lower()}/pulls/16598":
            return {"number": 16598, "state": "closed" if merged else "open",
                    "merged_at": "2026-11-15T00:00:00Z" if merged else None,
                    "html_url": f"https://github.com/{repo}/pull/16598", "base": {"ref": "main"},
                    "head": {"sha": "c" * 40}}
        if optional:
            return None
        raise evidence.ScreeningEvidenceUnavailable("test dependency read unavailable")

    monkeypatch.setattr(evidence, "_get", get)
    return calls


def model_response(monkeypatch, *, private=0.0, pending=0.0, unknown=0.0, eligible=0.9, missing=None):
    calls = []

    def respond(request, **kwargs):
        calls.append(json.loads(request.data))
        answers = {"eligible": {"noul": eligible}, "private_disclosure": {"noul": private},
                   "unmet_prerequisite": {"noul": pending}, "prerequisite_unknown": {"noul": unknown}}
        answers.pop(missing, None)
        return io.BytesIO(json.dumps({"answers": answers}).encode())

    monkeypatch.setattr("scout_v2.workers.openjev.urllib.request.urlopen", respond)
    return calls


def test_real_dify_vulnerability_is_screened_with_full_private_disclosure_policy(monkeypatch):
    fixture = CASES["dify_private_disclosure"]
    candidate = item("dify_private_disclosure")
    policy_reads(monkeypatch, candidate["repo"], security=fixture["security_policy"],
                 contributing=fixture["contribution_excerpt"])
    requests = model_response(monkeypatch, private=0.99, eligible=0.01)
    result = data.fine_screen_issue(SimpleNamespace(), candidate, lane="open")
    assert result["usable"] is False and result["blocking_gate"] == "private_disclosure"
    assert "私报" in result["reason"] and "SECURITY.md" in result["reason"]
    assert fixture["security_policy"] in requests[0]["state"]["repo_rules"]
    assert candidate["body_excerpt"] == requests[0]["state"]["body"]
    assert result["screening_context_version"] == 2


@pytest.mark.parametrize("merged", [False, True])
def test_real_qwen_collaborator_coordination_uses_current_pr_status(monkeypatch, merged):
    candidate = item("qwen_prerequisite")
    policy_reads(monkeypatch, candidate["repo"], merged=merged)
    requests = model_response(monkeypatch, pending=0.0 if merged else 0.99)
    result = data.fine_screen_issue(SimpleNamespace(), candidate, lane="open")
    assert result["usable"] is merged
    state = requests[0]["state"]
    assert state["comments"][0]["association"] == "COLLABORATOR"
    assert state["comments"][0]["author"] == "qwen-code-review-bot"
    assert "落定之后" in state["comments"][0]["body"]
    facts = state["prerequisite_pull_requests"]
    assert len(facts) == 1 and facts[0]["number"] == 16598 and facts[0]["merged"] is merged
    assert facts[0]["mentions"][0]["association"] == "COLLABORATOR"
    if not merged:
        assert "16598" in result["reason"] and "open" in result["reason"]


@pytest.mark.parametrize("body", [
    "Login returns an unexpected 403 for an authorized owner; no privilege bypass is involved.",
    "Fix the spelling of the security documentation heading.",
    "Authentication tests fail because the test clock is not isolated.",
    "Related discussion #16598 covers a different feature.",
    "Previously we needed #16598, but that requirement is withdrawn; this can land independently.",
])
def test_terms_links_and_withdrawn_requirements_do_not_hard_filter(monkeypatch, body):
    candidate = item("qwen_prerequisite")
    candidate.update(body_excerpt=body, issue_comments=[])
    policy_reads(monkeypatch, candidate["repo"])
    model_response(monkeypatch)
    assert data.fine_screen_issue(SimpleNamespace(), candidate, lane="open")["usable"] is True


@pytest.mark.parametrize("text", ["Do not implement until `#16598` has merged.", "需先合并 #16598，然后再处理。"])
def test_reference_extraction_is_bilingual_and_preserves_inline_identifiers(monkeypatch, text):
    candidate = item("qwen_prerequisite")
    candidate.update(body_excerpt=text, issue_comments=[])
    policy_reads(monkeypatch, candidate["repo"])
    assert evidence.prerequisite_facts(candidate)[0]["number"] == 16598


def test_bare_pr_mention_does_not_trigger_dependency_network_requests(monkeypatch):
    candidate = item("qwen_prerequisite")
    candidate.update(body_excerpt="Related PR #16598 has useful background.", issue_comments=[])
    monkeypatch.setattr(evidence, "_get", lambda *a, **kw: pytest.fail("not a stated prerequisite"))
    assert evidence.prerequisite_facts(candidate) == []


def test_docling_discussion_reference_is_not_looked_up_as_an_issue(monkeypatch):
    candidate = item("qwen_prerequisite")
    candidate.update(repo="docling-project/docling", number=3671, body_excerpt="", issue_comments=[{
        "body": "Measured on Windows 11 while debugging discussion #3829 (same error signature): "
                "the conversion succeeds after the upgrade.",
    }])
    monkeypatch.setattr(evidence, "_reference_state", lambda *args: pytest.fail("discussion is not an issue"))
    assert evidence.prerequisite_facts(candidate) == []


def test_policy_fetch_error_is_retryable_and_never_calls_ai(monkeypatch):
    monkeypatch.setattr(evidence, "_get", lambda *a, **kw: (_ for _ in ()).throw(
        evidence.ScreeningEvidenceUnavailable("policy unavailable")))
    monkeypatch.setattr(OpenJevClient, "score_issue", lambda *a: pytest.fail("must not triage without policy"))
    verdict = data.fine_screen_issue(SimpleNamespace(), item("dify_private_disclosure"), lane="open")
    assert verdict["usable"] is None and "policy unavailable" in verdict["reason"]


def test_dependency_fetch_error_is_retryable_not_formal_rejection(monkeypatch):
    candidate = item("qwen_prerequisite")
    monkeypatch.setattr(data, "repo_rules_text", lambda _: "complete cached repository policy")
    monkeypatch.setattr(evidence, "_get", lambda *a, **kw: (_ for _ in ()).throw(
        evidence.ScreeningEvidenceUnavailable("dependency unavailable")))
    monkeypatch.setattr(OpenJevClient, "score_issue", lambda *a: pytest.fail("dependency state missing"))
    verdict = data.fine_screen_issue(SimpleNamespace(), candidate, lane="open")
    assert verdict["usable"] is None and "dependency unavailable" in verdict["reason"]


@pytest.mark.parametrize("status", [403, 429, 500])
def test_optional_policy_is_only_absent_on_confirmed_404(monkeypatch, status):
    monkeypatch.setattr(evidence.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        returncode=1, stdout=json.dumps({"status": str(status), "message": "not available"})))
    with pytest.raises(evidence.ScreeningEvidenceUnavailable):
        evidence._get("repos/example/repo/contents/SECURITY.md", optional=True)


def test_confirmed_404_is_distinct_from_failed_fetch(monkeypatch):
    monkeypatch.setattr(evidence.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        returncode=1, stdout='{"status":"404"}'))
    assert evidence._get("repos/example/repo/contents/SECURITY.md", optional=True) is None


def test_missing_reference_is_evidence_not_a_retry(monkeypatch):
    candidate = {**item("qwen_prerequisite"), "repo": "rancher/rancher", "number": 59105,
                 "body_excerpt": "Background on this dependency appears in rancher/image-scanning#2423.",
                 "issue_comments": []}
    calls = []

    def get(path, *, optional=False):
        assert optional
        calls.append(path)
        return None

    monkeypatch.setattr(evidence, "_get", get)
    monkeypatch.setattr(evidence, "_edge_evidence", lambda *_: None)
    monkeypatch.setattr(data, "repo_rules_text", lambda _: "Repository rules")
    requests = model_response(monkeypatch)
    assert data.fine_screen_issue(SimpleNamespace(), candidate, lane="open")["usable"] is True
    fact, = requests[0]["state"]["prerequisite_pull_requests"]
    assert (fact["repo"], fact["number"], fact["state"]) == ("rancher/image-scanning", 2423, "not_found")
    assert len(calls) == 2

    candidate["body_excerpt"] = "Blocked by rancher/image-scanning#2423"
    assert evidence.coarse_prerequisite_blocker(candidate) == (
        "明确前置依赖无法访问 · rancher/image-scanning#2423 · GitHub HTTP 404")
    assert len(calls) == 2


@pytest.mark.parametrize("number,title,body,reason", [
    (2900, "ci: selected upgrade-acceptance is skipped by its nightly-only dependency",
     "## Problem\n.github/workflows/master.yml defines the acceptance job.\n"
     "## Requested fix\nRemove the nightly job from `upgrade-acceptance.needs`.", "需要修改 CI 工作流"),
    (2901, "ci: a red CI preflight does not block the merge",
     "## Problem\nA failing check was reported as a downstream skip.\n"
     "## Requested fix\nAdd `needs.quality.result` to the condition. "
     "Ruleset 9930477 declares no `required_status_checks`, so CI preflight needs to be required.",
     "需要仓库管理员调整合并规则"),
    (0, "ci: application crashes on CI", "## Requested fix\nHandle empty values in `src/app.py`.", None),
    (0, "fix parser crash found in CI", "CI output from `.github/workflows/master.yml`.\n"
     "## Requested fix\nHandle empty values in `src/app.py`.", None),
])
def test_powercontext_workflow_and_repository_settings_are_coarse_blockers(number, title, body, reason):
    repo = "oceanbase/powercontext"
    engine = SimpleNamespace(repos_cfg={"repositories": {repo: {}}})
    issue = {"repo": repo, "number": number, "context_complete": True, "title": title, "body_excerpt": body}
    assert data.coarse_issue_blockers(engine, issue, lane="open") == ([reason] if reason else [])


@pytest.mark.parametrize("merged,exists_on_default,expected", [(False, False, True), (True, False, False),
                                                             (False, True, False)])
def test_gptme_followup_only_in_unmerged_pr(monkeypatch, merged, exists_on_default, expected):
    repo = "gptme/gptme"
    head = "ae20b64" + "a" * 33
    engine = SimpleNamespace(repos_cfg={"repositories": {repo: {}}})
    issue = {"repo": repo, "number": 5389, "context_complete": True, "title": "server: metadata PATCH status",
             "body_excerpt": "## Where\n`gptme/server/api_v2.py` (head `ae20b64`) handles the request. "
             "Supporting code is in `gptme/logmanager/metadata.py`.\n## Context\n"
             "Found by the AI reviewer on gptme/gptme#5204. Filed as a follow-up rather than fixed in place."}
    seen = []

    def lookup(target, number):
        seen.append((target, number))
        return {"kind": "pull_request", "state": "closed" if merged else "open", "merged": merged, "head_sha": head}

    def content(path, *, optional):
        assert optional
        return {"type": "file"} if (exists_on_default or "?ref=" in path or path.endswith("api_v2.py")) else None

    monkeypatch.setattr(evidence, "_reference_state", lookup)
    monkeypatch.setattr(evidence, "_get", content)
    assert bool(data.coarse_issue_blockers(engine, issue, lane="open")) is expected
    assert seen == [(repo, 5204)]
    seen.clear()
    issue["body_excerpt"] = "## Related\nSee gptme/gptme#5204 for background."
    assert data.coarse_issue_blockers(engine, issue, lane="open") == []
    assert not seen


@pytest.mark.parametrize("repo,number,dependency,title,body,path,marker", [
    ("gptme/gptme", 5400, 5392, "subagent tool deferral: hoist availability lookup",
     "Two P2 notes from the consensus gate on #5392 (head `20139e3f75`), kept as follow-ups.\n"
     "## 1. Duplicate tool lookup\n`gptme/config/cli_setup.py` — "
     "The deferral branch runs `matching_allowlist_tools(item, get_available_tools())`.",
     "gptme/config/cli_setup.py", "matching_allowlist_tools(item, get_available_tools())"),
    ("agentgateway/agentgateway", 4592, 4394, "JWKS: retry policy for nonexistent hosts (NXDOMAIN)",
     "The resource manager retries every 15s. After #4591 the log says `no such host`.\n\n"
     "Observed with #4394: config loads, its verifier rejects all tokens, "
     "and `failed to refresh resource` is logged.",
     "crates/agentgateway/src/serdes.rs",
     "Err(e) if is_retryable_jwks_fetch_error(&e) && resources.retries_failed_fetches()"),
])
@pytest.mark.parametrize("scenario", ["branch_only", "merged", "on_default", "no_proof",
                                     "plain_reference", "unrelated_observation"])
def test_only_confirmed_pr_specific_code_blocks(
    monkeypatch, repo, number, dependency, title, body, path, marker, scenario,
):
    head = "20139e3f75" + "a" * 30
    original = "existing code in the same file"
    if scenario == "plain_reference":
        body = f"See #{dependency} for background."
    elif scenario == "unrelated_observation":
        body = f"Observed with #{dependency}: the toolbar button is misaligned."
    issue = {"repo": repo, "number": number, "title": title, "body_excerpt": body, "context_complete": True}
    engine = SimpleNamespace(repos_cfg={"repositories": {repo: {}}})
    lookups = []

    def lookup(target, pull):
        lookups.append((target, pull))
        return {"kind": "pull_request", "state": "closed" if scenario == "merged" else "open",
                "merged": scenario == "merged", "head_sha": head}

    def document(target, file, ref=None):
        assert (target, file) == (repo, path)
        assert ref in {None, head}
        present = (ref == head and scenario != "no_proof") or scenario == "on_default"
        return {"content": marker if present else original}

    monkeypatch.setattr(evidence, "_reference_state", lookup)
    monkeypatch.setattr(evidence, "_document", document)
    reason = f"默认分支不含受影响代码 · 前置 PR #{dependency} 尚未合并 · {path}"
    assert data.coarse_issue_blockers(engine, issue, lane="open") == (
        [reason] if scenario == "branch_only" else [])
    assert lookups == ([] if scenario in {"plain_reference", "unrelated_observation"} else [(repo, dependency)])


@pytest.mark.parametrize("scenario", ["missing", "present", "foreign_reference_only"])
def test_docling_5802_reports_other_project_source(monkeypatch, scenario):
    repo = "docling-project/docling"
    path = "genon/preprocessor/worker/runner.py"
    body = "data-ingestion-pipeline 의 `/workflows`(genonai/data-ingestion-pipeline482)가 사용.\n"
    if scenario != "foreign_reference_only":
        body += f"전처리기 worker 는 activity 폴더를 전부 등록(`{path}` `registry.build(entries)`)"
    issue = {"repo": repo, "number": 5802, "body_excerpt": body, "context_complete": True}
    engine = SimpleNamespace(repos_cfg={"repositories": {repo: {}}})
    calls = []

    def content(endpoint, *, optional):
        calls.append(endpoint)
        assert optional
        return {"type": "file"} if scenario == "present" else None

    monkeypatch.setattr(evidence, "_get", content)
    assert data.coarse_issue_blockers(engine, issue, lane="open") == (
        [f"报告涉及其他项目，当前仓库默认分支缺少所述源码 · {path}"] if scenario == "missing" else [])
    assert calls == ([] if scenario == "foreign_reference_only" else [f"repos/{repo}/contents/{path}"])


@pytest.mark.parametrize("scenario", ["branch_only", "merged", "on_default", "no_symbol", "ordinary_link"])
def test_gptme_5715_resolves_symbol_against_followup_pr(monkeypatch, scenario):
    repo = "gptme/gptme"
    head = "36534c7c4045791aba39fc1e447d40197b1dcc50"
    path = "gptme/server/session_catalog.py"
    body = (f"## Problem\n\nFollow-up from gptme/gptme#5708, reviewed head `{head[:12]}`.\n\n"
            "`ExternalScanCache.get()` serializes first requests for the same provider/days window.")
    if scenario == "ordinary_link":
        body = body.replace("Follow-up from", "For discussion see")
    issue = {"repo": repo, "number": 5715, "body_excerpt": body, "context_complete": True}
    engine = SimpleNamespace(repos_cfg={"repositories": {repo: {}}})
    monkeypatch.setattr(evidence, "_CACHE", {})
    lookups = []

    def lookup(target, number):
        lookups.append((target, number))
        return {"kind": "pull_request", "state": "closed" if scenario == "merged" else "open",
                "merged": scenario == "merged", "head_sha": head}

    def read(endpoint, *, optional=False):
        if endpoint == f"repos/{repo}/pulls/5708/files?per_page=100":
            name = "DifferentCache" if scenario == "no_symbol" else "ExternalScanCache"
            return [{"filename": path, "status": "added", "patch": f"+class {name}:\n+    def get(self):"}]
        assert optional
        if endpoint == f"repos/{repo}/contents/{path}":
            return {"type": "file"} if scenario == "on_default" else None
        assert endpoint == f"repos/{repo}/contents/{path}?ref={head}"
        return {"type": "file"}

    monkeypatch.setattr(evidence, "_reference_state", lookup)
    monkeypatch.setattr(evidence, "_get", read)
    assert data.coarse_issue_blockers(engine, issue, lane="open") == (
        [f"默认分支不含受影响代码 · 前置 PR #5708 尚未合并 · {path}"] if scenario == "branch_only" else [])
    assert lookups == ([] if scenario == "ordinary_link" else [(repo, 5708)])


@pytest.mark.parametrize("found", [False, True])
def test_openviking_feature_component_checked_on_default_branch(monkeypatch, found):
    repo = "volcengine/OpenViking"
    scope = {"branch": "feat/vika", "component": "SuperAgent", "path": "superagent/packages/daemon"}
    engine = SimpleNamespace(repos_cfg={"repositories": {repo: {"feature_branch_scope": scope}}})
    issue = {"repo": repo, "number": 8591, "context_complete": True,
             "title": "Accepted inbox input stays queued after a restart",
             "body_excerpt": "Reproduced on feat/vika."}
    calls = []

    def get(path, *, optional):
        assert optional
        calls.append(path)
        return [] if found else None

    monkeypatch.setattr(evidence, "_get", get)
    assert data.coarse_issue_blockers(engine, issue, lane="open") == (
        [] if found else ["默认分支不含 SuperAgent · 该问题涉及 feat/vika"])
    assert data.coarse_issue_blockers(engine, {**issue, "body_excerpt": "Ordinary issue"}, lane="open") == []
    assert calls == [f"repos/{repo}/contents/superagent/packages/daemon"]


def test_policy_cache_retains_full_documents_without_refetching(monkeypatch):
    calls = policy_reads(monkeypatch, "example/repo", security="Private reporting policy\n" * 800)
    first = evidence.render_repository_policy("example/repo")
    count = len(calls)
    assert evidence.render_repository_policy("example/repo") == first
    assert len(calls) == count and first.count("Private reporting policy") == 800


def test_policy_failure_cache_does_not_become_an_empty_success(monkeypatch):
    calls = []
    monkeypatch.setattr(evidence, "_get", lambda *a, **kw: calls.append(a) or (_ for _ in ()).throw(
        evidence.ScreeningEvidenceUnavailable("unavailable")))
    for _ in range(2):
        with pytest.raises(evidence.ScreeningEvidenceUnavailable):
            evidence.repository_policy_documents("example/repo")
    assert len(calls) == 1


def test_context_fingerprint_tracks_policy_comments_and_dependency_state(monkeypatch):
    candidate = item("qwen_prerequisite")
    policy_reads(monkeypatch, candidate["repo"])
    first = evidence.build_screening_context(candidate, "policy version one")
    assert evidence.build_screening_context(candidate, "policy version one") == first
    changed = evidence.build_screening_context(candidate, "policy version two")
    assert changed["screening_evidence_sha256"] != first["screening_evidence_sha256"]
    candidate["issue_comments"][0]["body"] += "\nThis requirement is withdrawn."
    assert evidence.build_screening_context(candidate, "policy version one")["screening_evidence_sha256"] != first["screening_evidence_sha256"]


def test_missing_safety_answer_is_rejected_after_three_inline_retries(monkeypatch):
    calls = model_response(monkeypatch, missing="private_disclosure")
    monkeypatch.setattr("scout_v2.workers.openjev.time.sleep", lambda seconds: None)
    result = OpenJevClient().score_issue({"screening_context_version": 2})
    assert len(calls) == 4
    assert result["usable"] is False and result["blocking_gate"] == "screening_api_error"
    assert "已重试 3 次" in result["reason"]


def test_fine_screen_succeeds_after_inline_transport_retries(monkeypatch):
    calls = []

    def respond(request, **kwargs):
        calls.append(request.data)
        if len(calls) <= 3:
            raise TimeoutError()
        return io.BytesIO(b'{"answers":{"eligible":{"noul":0.9}}}')

    monkeypatch.setattr("scout_v2.workers.openjev.urllib.request.urlopen", respond)
    monkeypatch.setattr("scout_v2.workers.openjev.time.sleep", lambda seconds: None)
    assert OpenJevClient().score_issue({})["usable"] is True
    assert len(calls) == 4 and len(set(calls)) == 1


def test_unresolved_semantic_prerequisite_is_a_fine_rejection(monkeypatch):
    calls = model_response(monkeypatch, unknown=0.99)
    result = OpenJevClient().score_issue({"screening_context_version": 2})
    assert len(calls) == 1
    assert result["usable"] is False and result["blocking_gate"] == "prerequisite_unknown"


@pytest.mark.parametrize("dependency_state,comments,expected", [
    ("open", [], "仍开放"),
    ("closed", [], None),
    ("unavailable", [], "状态未确认"),
    ("open", [{"author": "maintainer", "association": "MEMBER", "body": "该依赖已撤回。"}], None),
])
def test_powercontext_hard_issue_dependency_uses_coarse_screen(monkeypatch, dependency_state, comments, expected):
    repo = "oceanbase/powercontext"
    engine = SimpleNamespace(repos_cfg={"repositories": {repo: {}}})
    issue = {"repo": repo, "number": 2851, "context_complete": True, "reporter": "AlexStocks",
             "body_excerpt": "状态：APPROVED / STARTABLE\n"
             "- 硬依赖：#2849 关闭并冻结统一 parser/locator 和评测基线后才能开始格式实现；"
             "可与 #2850 并行。", "issue_comments": comments}

    def get_fact(target, number):
        assert (target, number) == (repo, 2849)
        if dependency_state == "unavailable":
            raise evidence.ScreeningEvidenceUnavailable("GitHub 读取失败，待重试")
        return {"kind": "issue", "state": dependency_state}

    monkeypatch.setattr(evidence, "_reference_state", get_fact)
    if expected is None:
        assert data.coarse_issue_blockers(engine, issue, lane="open") == []
    else:
        monkeypatch.setattr(OpenJevClient, "score_issue", lambda *a: pytest.fail("must stop before fine screen"))
        blockers, verdict = data.screen_issue(engine, issue, lane="open", timeline=[])
        assert len(blockers) == 1 and "#2849" in blockers[0] and expected in blockers[0]
        assert verdict["reason"] == "not screened"


def test_semantic_questions_reject_keyword_shortcuts_and_public_issue_authorization(monkeypatch):
    calls = model_response(monkeypatch)
    OpenJevClient().score_issue({"screening_context_version": 2})
    instructions = " ".join(question["instructions"] for question in calls[0]["questions"].values())
    assert "public issue" in instructions and "not authorization" in instructions
    assert "COLLABORATOR" in instructions and "Already merged" in instructions
    assert "Chinese/English" in instructions and "keywords alone" in instructions


def test_feasibility_screening_requires_evidence_not_environment_or_language_shortcuts(monkeypatch):
    calls = model_response(monkeypatch)
    OpenJevClient().score_issue({"screening_context_version": 2})
    questions = calls[0]["questions"]
    assert set(questions) == {"eligible", "private_disclosure", "unmet_prerequisite", "prerequisite_unknown"}
    instructions = questions["eligible"]["instructions"]
    assert "Reject feasibility only when concrete evidence establishes" in instructions
    assert "service cannot be obtained" in instructions and "broad architectural change" in instructions
    assert "not repository name" in instructions and "programming language" in instructions
    assert "normal dependency installation and code investigation belong to repair" in instructions
    assert "Do not demand a completed code investigation" in instructions
    assert "or an unavailable test environment" not in instructions


def test_original_qwen_path_evidence_reaches_feasibility_question_without_rewriting(monkeypatch):
    candidate = item("qwen_prerequisite")
    # The real final review found getHistoryShallow copying Part objects; idealized
    # direct metadata attachment did not exercise loss along that actual path.
    candidate["issue_comments"].append({
        "author": "reviewer", "association": "COLLABORATOR", "author_type": "User",
        "body": "getHistoryShallow copies Part objects with spread. Non-enumerable recovery handles "
                "are lost here. 直接给中间对象加元数据不会覆盖真实入口的复制路径。",
    })
    policy_reads(monkeypatch, candidate["repo"], merged=True)
    calls = model_response(monkeypatch)
    result = data.fine_screen_issue(SimpleNamespace(), candidate, lane="open")
    assert result["usable"] is True  # Test transport, not a mocked claim of model reasoning.
    assert calls[0]["state"]["comments"][-1]["body"] == candidate["issue_comments"][-1]["body"]
    instructions = calls[0]["questions"]["eligible"]["instructions"]
    assert "real user-facing entry point" in instructions
    assert "idealized intermediate object" in instructions
    assert "parsing, serialization, copying or adapters" in instructions
