"""Advance a single Feishu OpenAI profile validation through trusted Actions."""

import json
import subprocess
import tempfile
import time
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .console_models import OPENAI_SECRET, rotate_opencode_key

REPO = "xixi-box/oss-scout"
WORKFLOW = "openai-profile-validation.yml"
STAGING_SECRET = "OPENCODE_OPENAI_VALIDATION_KEY"
STATE = "_openai_validation"
REASONS = {
    "invalid_api_key": "OpenAI 拒绝密钥（HTTP 401）",
    "region": "OpenAI 拒绝当前 runner 的出站地区（HTTP 403）",
    "model": "OpenAI 模型不存在或当前项目无法访问",
    "forbidden": "OpenAI 拒绝请求（HTTP 403）",
    "quota": "OpenAI 余额、配额或限流异常",
    "transport": "OpenAI 连接或请求超时",
    "credential_changed": "待验证密钥已变化",
    "response": "OpenCode 未收到预期回复，请核对模型和思考强度",
}


def _gh(*args, payload=None):
    try:
        response = subprocess.run(["gh", *args], input=payload, capture_output=True, encoding="utf-8",
                                  errors="replace", timeout=18, check=False)
        if response.returncode == 0:
            return response.stdout
    except (OSError, subprocess.TimeoutExpired):
        pass
    raise RuntimeError("GitHub Actions 请求失败")


def _dispatch(profile, token):
    data = _gh("api", f"repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches", "--method", "POST",
               "-H", "X-GitHub-Api-Version: 2026-03-10", "--input", "-", payload=json.dumps({
                   "ref": "main", "inputs": {
                       "request_id": token,
                       "model": profile["opencode_openai_model"],
                       "variant": profile["opencode_openai_variant"],
                       "credential_sha256": sha256(profile["opencode_openai_key"].encode()).hexdigest(),
                   },
               }))
    return int(json.loads(data)["workflow_run_id"])


def _failure_reason(run_id):
    try:
        with tempfile.TemporaryDirectory() as target:
            _gh("run", "download", str(run_id), "-R", REPO, "-n", "openai-validation-result", "-D", target)
            result = json.loads((Path(target) / "result.json").read_text(encoding="utf-8"))
        return REASONS.get(result["reason"], "Actions 验证未通过")
    except (RuntimeError, ValueError, OSError, KeyError, TypeError):
        return "Actions 验证未通过，请查看工作流"


def advance_openai_validation(root, profile, values):
    """Return a Feishu status or an empty string after promoting the tested key."""
    fingerprint = sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()
    state = dict(values.get(STATE) or {})
    now = int(time.time())
    if state.get("fingerprint") != fingerprint:
        state = {"fingerprint": fingerprint, "token": uuid4().hex, "started": now}
        values[STATE] = state
        return "OpenAI 配置待校验"
    token = state["token"]
    run_id = state.get("run_id")
    suffix = f" · Actions #{run_id}" if run_id else ""
    if state.get("failure"):
        return f"OpenAI 校验失败 · {state['failure']}{suffix}"
    if now - state["started"] > 1800:
        state["failure"] = "等待 Actions 验证超时"
    elif not run_id:
        try:
            rotate_opencode_key(root, profile["opencode_openai_key"], secret=STAGING_SECRET)
            state["run_id"] = _dispatch(profile, token)
            suffix = f" · Actions #{state['run_id']}"
        except (RuntimeError, ValueError, KeyError, TypeError):
            state["failure"] = "无法提交托管 Actions 验证，检查工作流和密钥权限"
    elif now >= state.get("poll_at", 0):
        state["poll_at"] = now + 15
        try:
            run = json.loads(_gh("api", f"repos/{REPO}/actions/runs/{run_id}"))
            if (run.get("display_title") != f"OpenAI profile {token}" or run.get("head_branch") != "main"
                    or run.get("event") != "workflow_dispatch"
                    or not str(run.get("path", "")).split("@")[0].endswith("/" + WORKFLOW)):
                state["failure"] = "Actions 验证记录与当前配置不匹配"
            elif run.get("status") == "completed":
                if run.get("conclusion") == "success":
                    rotate_opencode_key(root, profile["opencode_openai_key"], secret=OPENAI_SECRET)
                    values.pop(STATE, None)
                    return ""
                state["failure"] = _failure_reason(run_id)
        except (RuntimeError, ValueError, TypeError):
            # Keep the last known state during temporary API or secret promotion failures.
            values[STATE] = state
            return f"OpenAI 校验结果或密钥同步暂不可用，稍后重查{suffix}"
    values[STATE] = state
    if state.get("failure"):
        return f"OpenAI 校验失败 · {state['failure']}{suffix}"
    return f"OpenAI 配置校验中{suffix}"
