"""Bidirectional model settings in the existing Feishu Base."""

from hashlib import sha256
from pathlib import Path

from . import feishu_app, feishu_bitable as fb
from .console_models import effective_models, model_setting_error, read_models, rotate_opencode_key, write_models
from .console_models import DISPATCH_MODES, OPENAI_DEFAULTS, openai_profile_error
from .openai_validation import STATE as OPENAI_VALIDATION_STATE, advance_openai_validation

TABLE = "配置"
MODEL_TABLE_LAYOUT = 9
_OPENCODE_PROVIDER_COLUMN = "OpenCode 服务商"
_OPENCODE_PROVIDER_LABELS = {"go": "OpenCode Go", "openai": "OpenAI API"}
_OPENAI_COLUMNS = {"OpenAI Base URL": "opencode_openai_base", "OpenAI 模型名": "opencode_openai_model",
                   "OpenAI API 密钥": "opencode_openai_key", "OpenAI 思考强度": "opencode_openai_variant"}
PROVIDERS = {
    "运行设置": {"修复工具": "repair_agent",
                 "运行模式": "dispatch_mode", "最大并行任务数": "max_parallel_tasks",
                 "候选池大小": "candidate_pool_size", "每日 PR 额度": "daily_pr_quota"},
    "OpenCode": {"模型名": "repair_model", "API 密钥": "opencode_key",
                 "Base URL": "opencode_base", "思考强度": "opencode_variant"},
    "Codiv": {"模型名": "codiv_model", "API 密钥": "codiv_key", "Base URL": "codiv_base",
              "思考预算 (tokens)": "codiv_think"},
    "Codex": {"模型名": "codex_model", "思考强度": "codex_variant"},
}
FIELDS = [{"field_name": name, "type": 1} for name in (
    "键", "模型名", "API 密钥", "Base URL", "思考强度", "思考预算 (tokens)", "应用状态")]
FIELDS.extend({"field_name": name, "type": 1} for name in _OPENAI_COLUMNS)
FIELDS.append({"field_name": _OPENCODE_PROVIDER_COLUMN, "type": 3, "property": {
    "options": [{"name": name, "color": color} for color, name in enumerate(_OPENCODE_PROVIDER_LABELS.values())]}})
FIELDS.append({"field_name": "修复工具", "type": 3, "property": {
    "options": [{"name": "OpenCode", "color": 0}, {"name": "Codex", "color": 4}]}})
FIELDS.append({"field_name": "运行模式", "type": 3, "property": {
    "options": [{"name": name, "color": color} for color, name in enumerate(DISPATCH_MODES.values())]}})
FIELDS.extend({"field_name": name, "type": 2} for name in ("候选池大小", "每日 PR 额度", "最大并行任务数"))
_LIMIT_KEYS = {"candidate_pool_size", "daily_pr_quota", "max_parallel_tasks"}
_LEGACY = {"repair_model": "OpenCode 修复模型", "reply_model": "OpenCode 回复模型",
           "codiv_base": "Codiv Base URL", "codiv_model": "Codiv 细筛模型"}
_OLD_COLUMNS = {"当前生效", "修改为", "安全设置", "PR 评论触发", "回复模型"}
_BASE_URL_KEYS = {"codiv_base", "opencode_base", "opencode_openai_base"}


def _field_value(value, key):
    if key in _LIMIT_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(int(value)) if isinstance(value, int) or value.is_integer() else str(value)
    if isinstance(value, list) and len(value) == 1 and key in _BASE_URL_KEYS:
        value = value[0]
    if isinstance(value, dict) and key in _BASE_URL_KEYS:
        value = value.get("link")
    value = value.strip() if isinstance(value, str) else ""
    if key == "repair_agent":
        return value.lower()
    if key == "dispatch_mode":
        return next((mode for mode, label in DISPATCH_MODES.items() if label == value), value)
    return "" if key in {"opencode_variant", "opencode_openai_variant", "codex_variant", "codex_model"} and value in {
        "默认", "default"} else value


def _digest(value):
    return sha256(value.encode()).hexdigest()


def _table_request(table_url, method, path, payload=None):
    response = feishu_app._request(method, f"{table_url}/{path}", payload, token=feishu_app.tenant_token())
    if response.get("code") != 0:
        raise RuntimeError(f"Feishu model settings {method} {path}: {response.get('code')}")
    return response.get("data") or {}


def _sync_opencode_provider(root, remote, values, effective, last, next_last):
    saved_provider = effective["opencode_provider"]
    label = remote.get(_OPENCODE_PROVIDER_COLUMN) or _OPENCODE_PROVIDER_LABELS[saved_provider]
    provider = {name: key for key, name in _OPENCODE_PROVIDER_LABELS.items()}.get(label)
    if provider is None:
        return {}, "请选择 OpenCode Go 或 OpenAI API。"
    saved = {key: effective[key] for key in OPENAI_DEFAULTS}
    profile = {key: (_field_value(remote.get(column), key) if column in remote or key in last else saved[key])
               for column, key in _OPENAI_COLUMNS.items()}
    profile["opencode_openai_base"] = profile["opencode_openai_base"].rstrip("/")
    if provider == "go":
        values.pop(OPENAI_VALIDATION_STATE, None)
        if saved_provider != "go":
            values["opencode_provider"] = "go"
    else:
        error = openai_profile_error(profile)
        if error:
            return {}, error
        if profile != saved or saved_provider != "openai" or not values.get("_openai_hosted_validated"):
            if status := advance_openai_validation(root, profile, values):
                return {}, status
            values.update(profile, opencode_provider="openai", _openai_hosted_validated=True)
    next_last.update({key: _digest(value) for key, value in profile.items()})
    desired = {column: profile[key] or ("默认" if key == "opencode_openai_variant" else None)
               for column, key in _OPENAI_COLUMNS.items()}
    return {_OPENCODE_PROVIDER_COLUMN: label, **desired}, ""


def sync_model_settings(root: Path, model_lock) -> str:
    if not fb.configured(root):
        return ""
    app_token = fb._binding_app_token(root)
    binding = fb.load_binding(root)
    same_base = binding.get("app_token") == app_token
    table_id = binding.get("model_table_id") if same_base else None
    layout = binding.get("model_table_layout") if table_id else None
    migrating = layout != MODEL_TABLE_LAYOUT
    if not table_id:
        table_id = fb.find_or_create_table(app_token, TABLE, FIELDS)
        fb.save_binding(root, {"app_token": app_token, "model_table_id": table_id})
    elif migrating:
        fb.ensure_columns(app_token, table_id, FIELDS)
    table_url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}"
    if binding.get("model_table_name") != TABLE:
        response = feishu_app._request("PATCH", table_url, {"name": TABLE},
                                       token=feishu_app.tenant_token())
        if response.get("code") != 0:
            raise RuntimeError(f"Feishu settings table rename: {response.get('code')}")
        fb.save_binding(root, {"model_table_name": TABLE})
    records = fb.load_records(app_token, table_id)

    with model_lock:
        prior = read_models(root)
        values = dict(prior)
        effective = effective_models(root)
        last = dict(prior.get("_feishu_row_values") or {})
        next_last = dict(last)
        creates, updates = [], []
        open_code = records.get("OpenCode", {}).get("fields", {})
        provider_fields, provider_status = _sync_opencode_provider(root, open_code, values, effective, last, next_last)
        openai_blocked = bool(provider_status and open_code.get(_OPENCODE_PROVIDER_COLUMN) == "OpenAI API")
        for label, columns in PROVIDERS.items():
            existing = records.get(label)
            remote = existing["fields"] if existing else {}
            desired, errors = {}, []
            if label == "OpenCode":
                desired.update(provider_fields)
                if provider_status:
                    errors.append(provider_status + (" · 新任务使用 Codex" if openai_blocked else ""))
            for column, key in columns.items():
                current = effective[key]
                if existing:
                    entered = _field_value(remote.get(column), key)
                    if key == "opencode_base" and not entered and key not in last:
                        entered = current
                    if key in _LIMIT_KEYS | {"dispatch_mode"} and not entered and key not in last:
                        entered = current
                else:
                    old = records.get(_LEGACY.get(key), {}).get("fields", {})
                    entered = _field_value(old.get("修改为"), key)
                    if not entered or _digest(entered.rstrip("/") if key in _BASE_URL_KEYS else entered) == (
                            prior.get("_feishu_model_edits") or {}).get(key):
                        entered = current
                if key == "repair_agent" and openai_blocked and entered == "opencode":
                    values[key] = "codex"
                    desired[column] = "OpenCode"
                    next_last[key] = _digest("codex")
                    errors.append("OpenAI 配置待通过校验 · 当前使用 Codex")
                    continue
                if entered != current and (not existing or _digest(entered) != last.get(key)):
                    if key in _BASE_URL_KEYS:
                        entered = entered.rstrip("/")
                    elif key == "codiv_think" and not entered:
                        entered = "0"
                    error = model_setting_error(key, entered)
                    if not error and key == "repair_agent" and entered == "codex":
                        from .codex_auth import auth_ready, auth_transport, github_auth_state
                        configured = (github_auth_state(root) in ("ready", "in_use")
                                      if auth_transport(root) == "github_secrets" else auth_ready(root))
                        if not configured:
                            error = ("Codex GitHub Secrets 暂不可用" if auth_transport(root) != "broker"
                                     else "Codex 待登录 ChatGPT")
                    if not error and key == "codiv_think" and int(entered) and not str(
                            values.get("codiv_model") or effective["codiv_model"]).startswith(("openjev-", "jev-")):
                        error = "思考预算适用于 OpenJev 模型。"
                    if not error and key == "codiv_model" and not entered.startswith(("openjev-", "jev-")) and int(
                            values.get("codiv_think", effective["codiv_think"])):
                        error = "切换到其他模型前，请将思考预算设为 0。"
                    if not error and entered != current and key == "opencode_key":
                        try:
                            rotate_opencode_key(root, entered)
                        except (RuntimeError, ValueError) as exc:
                            error = str(exc)
                    if error:
                        errors.append(f"{column}：{error}")
                        if existing:
                            continue
                    else:
                        current = str(int(entered)) if key == "codiv_think" else entered
                        if current != effective[key]:
                            values[key] = current
                if key == "repair_agent":
                    desired[column] = {"opencode": "OpenCode", "codex": "Codex"}[current]
                elif key == "dispatch_mode":
                    desired[column] = DISPATCH_MODES[current]
                elif key in _LIMIT_KEYS:
                    desired[column] = int(current)
                else:
                    desired[column] = current or (
                        "默认" if key in {"opencode_variant", "codex_variant", "codex_model"} else None)
                next_last[key] = _digest(current)
            desired["应用状态"] = "；".join(errors) if errors else "已同步"
            if label == "Codex":
                from .codex_auth import auth_ready, auth_transport, github_auth_state
                if auth_transport(root) != "broker":
                    state = github_auth_state(root)
                    status = {"ready": " · GitHub Secrets 已配置", "in_use": " · GitHub Secrets 使用中"}.get(
                        state, " · GitHub Secrets 暂不可用")
                else:
                    status = " · ChatGPT 已登录" if auth_ready(root) else " · 待登录 ChatGPT"
                desired["应用状态"] = ("；".join(errors) if errors else "已同步") + status
            if existing:
                changed = {}
                for column, value in desired.items():
                    previous = remote.get(column)
                    setting = columns.get(column)
                    # Feishu may return a number column as text. A type-only
                    # difference must not write an older snapshot over an edit.
                    if setting in _LIMIT_KEYS:
                        previous = _field_value(previous, setting)
                    if previous != (str(value) if setting in _LIMIT_KEYS else value):
                        changed[column] = value
                if changed:
                    updates.append({"record_id": existing["record_id"], "fields": changed})
            else:
                creates.append({"fields": {"键": label, **desired}})

        values.pop("pr_comment_trigger", None)
        next_last.pop("pr_comment_trigger", None)
        next_last.pop("reply_model", None)
        if values != prior:
            write_models(root, values)
        applied = effective_models(root)
        if layout not in (6, 7, 8, MODEL_TABLE_LAYOUT) or any(
                effective[key] != applied[key] for key in {"dispatch_mode", "candidate_pool_size", "daily_pr_quota"}):
            _apply_runtime_limits(root, effective, applied)
        for action, batch in (("batch_create", creates), ("batch_update", updates)):
            if batch:
                _table_request(table_url, "POST", f"records/{action}", {"records": batch})
        if next_last != last:
            write_models(root, {**values, "_feishu_row_values": next_last})

    if migrating:
        old_names = {*_LEGACY.values(), "OpenCode API 密钥", "Codiv API 密钥"}
        stale = [records[name]["record_id"] for name in old_names if name in records]
        if stale:
            _table_request(table_url, "POST", "records/batch_delete", {"records": stale})
        fields = _table_request(table_url, "GET", "fields?page_size=100")
        for field in fields.get("items", []):
            if field["field_name"] in _OLD_COLUMNS:
                _table_request(table_url, "DELETE", f"fields/{field['field_id']}")
        fb.save_binding(root, {"app_token": app_token, "model_table_id": table_id, "model_table_layout": MODEL_TABLE_LAYOUT})
    return f"https://my.feishu.cn/base/{app_token}?table={table_id}"


def _apply_runtime_limits(root: Path, before: dict, after: dict) -> None:
    from .candidate_store import candidate_items, candidate_store_exists
    from .state_store import business_now, queue_transaction, rotate_staged_queue
    from .workers.auto_pipeline import _discovered_today, log

    if not candidate_store_exists(root):
        return
    now = business_now().isoformat()
    with queue_transaction(root) as queue:
        if (int(after["daily_pr_quota"]) > int(before["daily_pr_quota"])
                or (before.get("dispatch_mode") == "serial" and after.get("dispatch_mode") == "parallel")):
            for _, entry in candidate_items(queue, ("staged",)):
                if (entry.get("status") == "staged" and entry.get("defer_reason") == "daily_quota"
                        and _discovered_today(entry) and not entry.get("dispatch_started_at")
                        and not entry.get("direct_start_reserved_at")):
                    entry.update(defer_reason="execution_wait", eligible_at=now, updated_at=now)
        removed = rotate_staged_queue(root, queue)
    for key in removed:
        log(root, "queue_evicted", key, "configured rolling capacity")
