"""P4 测试：OpenCode CLI 客户端（事件流解析、真实 401 形状）+ 动态模型发现 + 回退链集成。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scout_v2.workers.model_fallback import (AuthError, ModelPolicy,  # noqa: E402
                                             PaidDisabledError, run_with_fallback)
from scout_v2.workers.opencode_client import (OpenCodeClient,  # noqa: E402
                                              discover_free_models)

# 实测（2026-10-25）opencode-go key 过期时的真实错误事件形状
REAL_401_EVENT = json.dumps({
    "type": "error",
    "timestamp": 1792857932966,
    "sessionID": "ses_x",
    "error": {"name": "APIError", "data": {
        "message": "This API key has expired.",
        "statusCode": 401, "isRetryable": False,
        "responseBody": '{"error":{"type":"authentication_error","code":"api_key_expired"}}',
        "metadata": {"url": "https://opencode.ai/zen/go/v1/chat/completions"}}}})


def test_openai_profile_switch_is_atomic(tmp_path, monkeypatch):
    from scout_v2 import console_models as cm, feishu_models as fm
    from scout_v2.schemas import Job
    from scout_v2.workers.repair import _ensure_opencode_auth

    from scout_v2 import openai_validation as validation

    rotated = []
    completed = {"value": False}
    monkeypatch.setattr(validation, "rotate_opencode_key",
                        lambda root, key, *, secret: rotated.append((key, secret)))
    monkeypatch.setattr(validation, "_dispatch", lambda profile, token: 123)
    monkeypatch.setattr(validation.time, "time", lambda: 120 if completed["value"] else 100)
    go = {"opencode_provider": "go", "repair_model": "opencode-go/example",
          "opencode_key": "go-test-fixture", "opencode_variant": "low"}
    effective = {**cm.OPENAI_DEFAULTS, **go}
    remote = {"OpenCode 服务商": "OpenAI API"}
    values, last = dict(go), {}
    _, error = fm._sync_opencode_provider(tmp_path, remote, values, effective, {}, last)
    assert "密钥" in error and values == go and not rotated

    remote.update({"OpenAI API 密钥": "api-test-fixture", "OpenAI Base URL": "https://example.com/v1"})
    _, error = fm._sync_opencode_provider(tmp_path, remote, values, effective, {}, last)
    assert "Base URL" in error and values == go and not rotated

    remote["OpenAI Base URL"] = cm.OPENAI_BASE
    _, status = fm._sync_opencode_provider(tmp_path, remote, values, effective, {}, last)
    assert "待校验" in status
    assert values["opencode_provider"] == "go" and not rotated
    token = values[validation.STATE]["token"]
    _, status = fm._sync_opencode_provider(tmp_path, remote, values, effective, {}, last)
    assert "Actions #123" in status
    assert rotated == [("api-test-fixture", validation.STAGING_SECRET)]
    def github(*args):
        assert args[-1].endswith("/123")
        return json.dumps({"display_title": f"OpenAI profile {token}", "head_branch": "main",
                           "event": "workflow_dispatch", "path": ".github/workflows/" + validation.WORKFLOW,
                           "status": "completed" if completed["value"] else "in_progress",
                           "conclusion": "success" if completed["value"] else None})
    monkeypatch.setattr(validation, "_gh", github)
    _, status = fm._sync_opencode_provider(tmp_path, remote, values, effective, {}, last)
    assert "校验中" in status and values["opencode_provider"] == "go"
    completed["value"] = True
    desired, error = fm._sync_opencode_provider(tmp_path, remote, values, effective, {}, last)
    assert not error and desired["OpenAI 模型名"] == "gpt-6.2-sol"
    assert rotated[-1] == ("api-test-fixture", cm.OPENAI_SECRET)
    assert validation.STATE not in values
    assert values["opencode_key"] == go["opencode_key"]
    cm.write_models(tmp_path, values)
    assert "opencode_openai_key" not in cm.public_models(tmp_path)
    job = Job()
    cm.configure_repair_job(tmp_path, job)
    assert job.model == "openai/gpt-6.2-sol#medium"
    assert "api-test-fixture" not in json.dumps(job.to_dict())

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("OPENCODE_API_KEY", "rotated-key")
    with pytest.raises(RuntimeError, match="dispatched configuration"):
        _ensure_opencode_auth(job)
    monkeypatch.setenv("OPENCODE_API_KEY", "api-test-fixture")
    assert _ensure_opencode_auth(job) == "openai"
    auth = tmp_path / ".local/share/opencode/auth.json"
    assert json.loads(auth.read_text()) == {"openai": {"type": "api", "key": "api-test-fixture"}}

    effective = dict(values)
    remote = {**desired, "OpenCode 服务商": "OpenCode Go"}
    _, error = fm._sync_opencode_provider(tmp_path, remote, values, effective, last.copy(), last)
    assert not error and len(rotated) == 2
    cm.write_models(tmp_path, values)
    assert cm.repair_model_selector(tmp_path) == "opencode-go/example#low"
    assert values["opencode_openai_key"] == "api-test-fixture"


def test_openai_run_uses_native_provider_and_medium(monkeypatch):
    from subprocess import CompletedProcess
    from scout_v2.workers import opencode_client as oc

    def run(cmd, **kwargs):
        assert cmd[1:6] == ["run", "-m", "openai/gpt-6.2-sol", "--variant", "medium"]
        assert kwargs["env"]["OPENCODE_DISABLE_PROJECT_CONFIG"] == "true"
        config = json.loads(kwargs["env"]["OPENCODE_CONFIG_CONTENT"])
        assert config["provider"]["openai"]["options"]["baseURL"] == "https://api.openai.com/v1"
        model = config["provider"]["openai"]["models"]["gpt-6.2-sol"]
        assert model["tool_call"] and model["variants"]["medium"]["reasoningEffort"] == "medium"
        return CompletedProcess(cmd, 0, stdout="OK", stderr="")

    client = OpenCodeClient()
    monkeypatch.setattr(oc.subprocess, "run", run)
    assert client.run("openai/gpt-6.2-sol#medium", "prompt") == (True, "OK")


@pytest.mark.parametrize("stderr,retryable", [
    ("", True),
    ("\n> build · deepseek-v4.1-flash\n\n→ Read OSSCOUT_TASK.md\n", True),
    ("→ Read web/src/utils/chat.ts\n", True),
    ("> build · deepseek-v4.1-flash\n→ Read model/parsers/parser.go\nparser_test.go:403: t.Run(\"starts in thinking state\")\nPASS\n", True),
    ("> build · deepseek-v4.1-flash\nError: You have no credits remaining", False),
    ("HTTP 401 invalid API key", False),
    ("→ Read OSSCOUT_TASK.md\nHTTP 429", False),
    ("unexpected diagnostic from another process", False),
])
def test_opencode_classifies_clean_empty_exit_without_retrying_in_place(tmp_path, monkeypatch, stderr, retryable):
    from subprocess import CompletedProcess
    from scout_v2.workers import opencode_client as oc

    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return CompletedProcess(cmd, 0, stdout="", stderr=stderr)

    monkeypatch.setattr(oc.subprocess, "run", run)
    ok, detail = OpenCodeClient(diagnostics_dir=tmp_path).run("opencode-go/fixture", "task")
    assert not ok and len(calls) == 1
    assert detail.startswith(oc.MODEL_COMMUNICATION_RETRY_PREFIX) is retryable
    assert "exit=0; stdout_chars=0" in detail
    if not retryable:
        assert stderr in detail
    diagnostic = json.loads((tmp_path / "opencode-commands.jsonl").read_text())
    assert diagnostic["response_kind"] == ("interrupted_empty_response" if retryable else "empty_response")
    assert diagnostic["attempt"] == 1
    assert diagnostic["stdout_chars"] == 0 and diagnostic["stderr_chars"] == len(stderr)
    assert (tmp_path / diagnostic["stderr_file"]).read_text(encoding="utf-8") == stderr


def test_hosted_validation_does_not_promote_failed_or_superseded_key(tmp_path, monkeypatch):
    from scout_v2 import console_models as cm, openai_validation as validation

    rotated = []
    monkeypatch.setattr(validation, "rotate_opencode_key", lambda root, key, *, secret: rotated.append(secret))
    monkeypatch.setattr(validation, "_dispatch", lambda profile, token: 101)
    monkeypatch.setattr(validation, "_failure_reason", lambda _: validation.REASONS["invalid_api_key"])
    profile = {**cm.OPENAI_DEFAULTS, "opencode_openai_key": "first-fixture"}
    values = {}
    validation.advance_openai_validation(tmp_path, profile, values)
    token = values[validation.STATE]["token"]
    validation.advance_openai_validation(tmp_path, profile, values)
    monkeypatch.setattr(validation, "_gh", lambda *args: json.dumps({
        "display_title": f"OpenAI profile {token}", "head_branch": "main",
        "event": "workflow_dispatch", "path": ".github/workflows/" + validation.WORKFLOW,
        "status": "completed", "conclusion": "failure"}))
    assert "HTTP 401" in validation.advance_openai_validation(tmp_path, profile, values)
    assert "HTTP 401" in validation.advance_openai_validation(tmp_path, profile, values)
    assert rotated == [validation.STAGING_SECRET]

    new_profile = {**profile, "opencode_openai_key": "new-fixture"}
    assert "待校验" in validation.advance_openai_validation(tmp_path, new_profile, values)
    assert values[validation.STATE]["token"] != token
    assert "run_id" not in values[validation.STATE]
    assert rotated == [validation.STAGING_SECRET]


def test_hosted_smoke_uses_exact_credential_and_model(tmp_path, monkeypatch):
    from hashlib import sha256
    from scripts import verify_openai_profile as smoke

    key = "fixture-key"
    monkeypatch.setenv("OPENCODE_API_KEY", key)
    monkeypatch.setenv("VALIDATE_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("VALIDATE_VARIANT", "medium")
    monkeypatch.setenv("VALIDATE_KEY_SHA256", "mismatch")
    assert smoke.check_profile() == "credential_changed"

    digest = sha256(key.encode()).hexdigest()
    monkeypatch.setenv("VALIDATE_KEY_SHA256", digest)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    def auth(job):
        assert job.opencode_key_sha256 == digest
        assert job.model == "openai/gpt-6.2-sol#medium"

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["read_only"] and kwargs["json_events"]

        def run(self, selector, prompt):
            assert selector == "openai/gpt-6.2-sol#medium"
            assert smoke.MARKER in prompt
            return True, smoke.MARKER

    monkeypatch.setattr(smoke, "_ensure_opencode_auth", auth)
    monkeypatch.setattr(smoke, "OpenCodeClient", Client)
    assert smoke.check_profile() == "ok"


class TestOpenCodeClient:
    def _client_with_stdout(self, stdout, rc=0, stderr=""):
        import scout_v2.workers.opencode_client as oc

        def fake_run(cmd, **kw):
            class P:
                pass
            p = P()
            p.stdout, p.stderr, p.returncode = stdout, stderr, rc
            return p
        c = OpenCodeClient()
        monkey = pytest.MonkeyPatch()
        monkey.setattr(oc.subprocess, "run", fake_run)
        return c, monkey

    def test_success_text_events(self):
        events = "\n".join([
            json.dumps({"type": "session", "id": "s1"}),
            json.dumps({"type": "text", "part": {"type": "text", "text": "OK"}}),
        ])
        c, monkey = self._client_with_stdout(events)
        ok, out = c.run("m", "p")
        monkey.undo()
        assert ok and out == "OK"

    def test_success_legacy_top_level_text(self):
        events = json.dumps({"type": "text", "text": "OLD SHAPE"})
        c, monkey = self._client_with_stdout(events)
        ok, out = c.run("m", "p")
        monkey.undo()
        assert ok and out == "OLD SHAPE"

    def test_real_401_event_classified(self):
        c, monkey = self._client_with_stdout(REAL_401_EVENT, rc=1)
        ok, detail = c.run("opencode-go/deepseek-v4-flash", "p")
        monkey.undo()
        assert not ok and "401" in detail and "expired" in detail

    def test_401_stops_chain_via_fallback(self):
        """真实 401 → AuthError 停链 + 报警，绝不换挡/付费。"""
        alerts = []
        c, monkey = self._client_with_stdout(REAL_401_EVENT, rc=1)
        policy = ModelPolicy(primary_models=["opencode-go/deepseek-v4-flash"],
                             free_preferences=["other/model"])
        with pytest.raises(AuthError):
            run_with_fallback(policy, c, "p", on_alert=alerts.append)
        monkey.undo()
        assert alerts

    def test_rate_limit_falls_through(self):
        ev = json.dumps({"type": "error", "error": {"name": "APIError", "data": {
            "message": "rate limited", "statusCode": 429}}})
        c, monkey = self._client_with_stdout(ev, rc=1)
        policy = ModelPolicy(primary_models=["a/1"], free_preferences=["b/2"])
        calls = {"n": 0}

        class Next:
            def run(self, model, prompt):
                calls["n"] += 1
                if model == "b/2":
                    return True, "done"
                # 委托给被 monkeypatch 的 c（返回 429）
                return c.run(model, prompt)

        model, out = run_with_fallback(policy, Next(), "p")
        monkey.undo()
        assert model == "b/2"

    def test_binary_missing(self, monkeypatch):
        import scout_v2.workers.opencode_client as oc
        def raise_fnf(cmd, **kw):
            raise FileNotFoundError()
        monkeypatch.setattr(oc.subprocess, "run", raise_fnf)
        ok, detail = OpenCodeClient().run("m", "p")
        assert not ok and "not found" in detail

    def test_empty_response(self):
        c, monkey = self._client_with_stdout("", rc=0)
        ok, detail = c.run("m", "p")
        monkey.undo()
        assert not ok and "empty" in detail


    def test_nested_session_env_cleared_and_dir_explicit(self, tmp_path, monkeypatch):
        """在 opencode 会话内调用时，子进程必须脱离父会话并把 workdir 显式传给 CLI。"""
        import scout_v2.workers.opencode_client as oc
        monkeypatch.setenv("OPENCODE", "1")
        monkeypatch.setenv("OPENCODE_PID", "12345")
        monkeypatch.setenv("PWD", "/tmp/elsewhere")
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(cmd=cmd, env=kw["env"], cwd=kw["cwd"])
            return type("P", (), {
                "stdout": json.dumps({"type": "text", "part": {"text": "OK"}}),
                "stderr": "", "returncode": 0})()
        monkeypatch.setattr(oc.subprocess, "run", fake_run)
        ok, _ = OpenCodeClient(workdir=tmp_path).run("m#high", "line1\nline2")
        assert ok
        assert seen["cmd"][2:6] == ["-m", "m", "--variant", "high"]
        assert "--dir" in seen["cmd"] and str(tmp_path) in seen["cmd"]
        assert seen["cmd"][-1] == "line1\nline2"
        assert "OPENCODE" not in seen["env"]
        assert "OPENCODE_PID" not in seen["env"]
        assert "PWD" not in seen["env"]


class TestResolveBinary:
    def test_shim_exe_extracted(self, tmp_path):
        """npm .cmd shim → 取旁边原生 .exe（绕过 cmd.exe 的换行截断）。"""
        import os
        import pytest
        if os.name != "nt":
            pytest.skip("Windows .cmd shim concept")
        from scout_v2.workers.opencode_client import _native_exe_from_shim
        exe = tmp_path / "node_modules" / "opencode-ai" / "bin" / "opencode.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
        shim = tmp_path / "opencode.cmd"
        shim.write_text('@ECHO off\r\n"%dp0%\\node_modules\\opencode-ai\\bin\\opencode.exe"   %*\r\n',
                        encoding="utf-8")
        assert _native_exe_from_shim(shim) == exe

    def test_shim_without_exe_returns_none(self, tmp_path):
        from scout_v2.workers.opencode_client import _native_exe_from_shim
        shim = tmp_path / "opencode.cmd"
        shim.write_text("@ECHO off\r\nopencode-js \"%*\"\r\n", encoding="utf-8")
        assert _native_exe_from_shim(shim) is None

    def test_resolve_prefers_native_exe_on_windows(self, tmp_path, monkeypatch):
        import os
        import shutil
        from scout_v2.workers import opencode_client as oc
        if os.name != "nt":
            pytest.skip("shim handling is Windows-specific")
        exe = tmp_path / "bin" / "opencode.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
        shim = tmp_path / "opencode.cmd"
        shim.write_text('"%dp0%\\bin\\opencode.exe" %*\n', encoding="utf-8")
        monkeypatch.setattr(shutil, "which", lambda _b: str(shim))
        assert oc.resolve_binary("opencode") == str(exe)


class TestDiscoverFreeModels:
    def test_filters_free_suffix(self, monkeypatch):
        import scout_v2.workers.opencode_client as oc
        monkeypatch.setattr(oc.subprocess, "run", lambda *a, **kw: type(
            "P", (), {"stdout": "opencode/a-free\nopencode/paid\n opencode/b-free \n",
                      "returncode": 0})())
        assert discover_free_models() == ["opencode/a-free", "opencode/b-free"]

    def test_cli_missing_empty(self, monkeypatch):
        import scout_v2.workers.opencode_client as oc
        def raise_fnf(*a, **kw):
            raise FileNotFoundError()
        monkeypatch.setattr(oc.subprocess, "run", raise_fnf)
        assert discover_free_models() == []


class TestPolicyConfig:
    def test_yaml_loads_fixed_mode(self):
        import yaml
        root = Path(__file__).resolve().parents[1]
        cfg = yaml.safe_load((root / "configs" / "model_policy.yaml").read_text(encoding="utf-8"))
        p = ModelPolicy.from_yaml(cfg)
        assert p.mode == "fixed"
        assert p.models()[0] == "opencode-go/deepseek-v4.1-flash"
        assert p.allow_paid_api is True          # 用户批准的订阅通道
        assert p.paid_fallback_enabled is False  # 无第二付费兜底

    def test_binary_resolved_via_which(self, monkeypatch, tmp_path):
        """Windows .cmd shim：binary 必须经 shutil.which 解析成可执行全路径。

        这条只对 Windows 有意义——名字里就写着 .cmd shim。Linux 上
        shutil.which("opencode") 返回裸名字是正常的，而 CI 跑在 ubuntu 上
        也没有 opencode 可执行文件。断言"一定是绝对路径"是把 Windows 的
        实现细节当成跨平台契约，2026-10-31 在公开仓库的托管 runner 上直接失败。
        """
        import os
        import pytest as _pytest

        if os.name != "nt":
            _pytest.skip("cmd shim resolution only applies on Windows")
        import shutil
        shim = str(tmp_path / "opencode.cmd")
        native = tmp_path / "opencode.exe"
        native.touch()
        (tmp_path / "opencode.cmd").write_text(f'"{native}" %*\n', encoding="utf-8")
        calls = []
        def which(name):
            calls.append(name)
            return shim
        monkeypatch.setattr(shutil, "which", which)
        c = OpenCodeClient()
        assert calls == ["opencode"]
        assert c.binary == str(native)
