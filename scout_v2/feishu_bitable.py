"""飞书多维表格的链接台账与批量差量同步。"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import threading
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from . import feishu_app

TABLE_NAME = "PR 记录"
REPO_TABLE_NAME = "仓库池"
PR_RECORD_SYNC_SECONDS = 30
FULL_TABLE_SYNC_SECONDS = 900
STATE_FILE = "feishu_bitable.json"
_BINDING_LOCK = threading.RLock()

CAND_TABLE_NAME = "候选池"
SCAN_TABLE_NAME = "扫描发现"
LINK_FIELDS = [{"field_name": "键", "type": 1}]
REPO_WEIGHT_FIELD = {"field_name": "仓库权重", "type": 2}
MERGED_PR_FIELD = {"field_name": "已合并 PR", "type": 2, "property": {"formatter": "0"}}
REPO_PARTICIPATION = "参与状态"
REPO_SCANNING = "扫描与贡献"
REPO_TRACK_ONLY = "仅跟踪存量 PR"
DATE_FORMAT = {"date_formatter": "yyyy-MM-dd HH:mm"}
def _status_field(name: str, colors: dict[str, int]) -> dict:
    return {"field_name": name, "type": 3, "property": {"options": [
        {"name": value, "color": color} for value, color in colors.items()
    ]}}


REPO_FIELDS = [*LINK_FIELDS, REPO_WEIGHT_FIELD, MERGED_PR_FIELD, {"field_name": "开放 PR", "type": 2},
               _status_field(REPO_PARTICIPATION, {REPO_SCANNING: 34, REPO_TRACK_ONLY: 43})]

PR_FIELDS = [*LINK_FIELDS, {"field_name": "标题", "type": 1},
             _status_field("PR 状态", {"open": 34, "merged": 40, "closed": 43}),
             {"field_name": "发现时间", "type": 5, "property": DATE_FORMAT},
             {"field_name": "创建时间", "type": 5, "property": DATE_FORMAT}]
SCAN_FIELDS = [*LINK_FIELDS, {"field_name": "发现时间", "type": 5, "property": DATE_FORMAT},
               {"field_name": "更新时间", "type": 5, "property": DATE_FORMAT},
               *({"field_name": name, "type": 1} for name in ("最终结果", "粗筛结果", "细筛结果"))]
CAND_FIELDS = [*LINK_FIELDS, {"field_name": "标题", "type": 1},
               {"field_name": "处理状态", "type": 1},
               REPO_WEIGHT_FIELD,
               {"field_name": "入队时间", "type": 5, "property": DATE_FORMAT}]


def _state_path(root: Path) -> Path:
    data_root = os.environ.get("OSSCOUT_DASHBOARD_ROOT", "")
    base = Path(data_root) if data_root else root
    return base / "state" / STATE_FILE


def load_binding(root: Path) -> dict:
    try:
        return json.loads(_state_path(root).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_binding(root: Path, binding: dict) -> None:
    from .state_store import atomic_json_write
    with _BINDING_LOCK:
        previous = load_binding(root)
        # Table IDs belong to a base. A new base must not inherit stale IDs.
        if (previous.get("app_token") and binding.get("app_token")
                and previous["app_token"] != binding["app_token"]):
            previous = {}
        updated = {**previous, **binding}
        if updated != previous:
            atomic_json_write(_state_path(root), updated)


def _binding_app_token(root: Path) -> str:
    """表格绑定：环境变量优先，其次 state 文件（首次发现后缓存）。"""
    env_tok = (os.environ.get("FEISHU_BITABLE_APP_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    return str(load_binding(root).get("app_token") or "")


def configured(root: Path) -> bool:
    """有应用凭证且表格已绑定（env 或 state），才算就绪。"""
    return feishu_app.app_configured() and bool(_binding_app_token(root))


def pr_table_url(root: Path) -> str:
    """Resolve the existing PR table without discovering or creating a new one."""
    import re
    binding = load_binding(root)
    app, table = _binding_app_token(root), str(binding.get("pr_table_id") or "")
    if app == "IiMGbnljvaosNdsBOyUcQFkEnhd" and not table:
        return f"https://my.feishu.cn/base/{app}?table=tblQktvgCCvceN9a"
    if (app == binding.get("app_token") and re.fullmatch(r"[A-Za-z0-9]+", app)
            and re.fullmatch(r"tbl[A-Za-z0-9]+", table)):
        return f"https://my.feishu.cn/base/{app}?table={table}"
    return ""


def link_key(label: str, kind: str) -> list[dict]:
    pattern = r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"
    match = re.fullmatch(pattern if kind == "repo" else pattern + r"#([0-9]+)", label)
    if not match:
        raise ValueError(f"Invalid GitHub key: {label!r}")
    path = match[1] if kind == "repo" else f"{match[1]}/{kind}/{match[2]}"
    return [{"type": "url", "text": label, "link": f"https://github.com/{path}"}]


def _timestamp(value) -> int | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    return int(parsed.timestamp() * 1000)


def row_to_fields(row: dict) -> dict:
    return {"键": link_key(f"{row['repo']}#{row['number']}", "pull"),
            "标题": row.get("title") or None, "PR 状态": row.get("state") or None,
            "发现时间": _timestamp(row.get("discovered_at")),
            "创建时间": _timestamp(row.get("created_at"))}


def repo_row_to_fields(row: dict) -> dict:
    return {"键": link_key(row["repo"], "repo"),
            "仓库权重": row.get("repo_weight", 0),
            "仓库类型": "荣誉仓库" if row.get("pool") == "honor" else "正式仓库",
            REPO_PARTICIPATION: REPO_SCANNING if row.get("issue_scan", True) else REPO_TRACK_ONLY,
            "用途": row.get("purpose") or None,
            "已合并 PR": int(row.get("merged_by_us", 0)),
            "开放 PR": row.get("open_by_us"),
            "备注": row.get("note") or None}


def scan_row_to_fields(row: dict) -> dict:
    from .state_store import STAGED_FULL_REASON

    status = row.get("status") or ""
    coarse, fine = row.get("coarse_reason"), row.get("fine_reason")
    if status in {"blocked", "unknown_repo", "too_fresh"}:
        result = f"粗筛淘汰 · {coarse}" if coarse else "粗筛淘汰"
        fine = (fine or "未执行") if coarse == STAGED_FULL_REASON else "未执行"
        coarse = coarse or "未通过"
    elif status == "screen_skipped":
        result, coarse, fine = f"已跳过 · {fine}", "通过", "未执行"
    elif status in {"queued", "rejected", "retry"}:
        result = {"queued": None, "rejected": "细筛淘汰", "retry": "待重试"}[status]
        if status == "rejected" and fine:
            result = f"{result} · {fine}"
        coarse = coarse or "通过"
        fine = fine or {"queued": "通过", "rejected": "未通过", "retry": "待重试"}[status]
    else:
        result = status or None
    result = row.get("final_result") or result
    pr_url = str(row.get("pr_url") or "")
    pr = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([0-9]+)", pr_url)
    if pr:
        label = {"closed": "PR 已关闭", "merged": "PR 已合并"}.get(row.get("pr_state"), "已开 PR")
        result = [{"type": "url", "text": f"{label} · {pr[1]}#{pr[2]}", "link": pr_url}]
    return {"键": link_key(row["key"], "issues"), "发现时间": _timestamp(row.get("first_seen")),
            "更新时间": _timestamp(row.get("last_activity")),
            "最终结果": result, "粗筛结果": coarse or None, "细筛结果": fine or None}


def cand_row_to_fields(row: dict) -> dict:
    return {"键": link_key(row["key"], "issues"), "标题": row.get("title") or None,
            "仓库权重": row.get("repo_weight", 0),
            "处理状态": row.get("queue_state") or None,
            "入队时间": (_timestamp(row.get("staged_at"))
                         or _timestamp(row.get("discovered_at")))}


def ensure_columns(app_token: str, table_id: str, fields: list) -> None:
    """Add missing fields and apply managed field migrations."""
    tok = feishu_app.tenant_token()
    url = (f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}"
           f"/tables/{table_id}/fields")
    body = feishu_app._request("GET", f"{url}?page_size=100", token=tok)
    if body.get("code") not in (0, None):
        raise RuntimeError(f"list fields: {body.get('code')} {body.get('msg')}")
    existing = {f["field_name"]: f for f in (body.get("data") or {}).get("items") or []}
    for spec in fields:
        name = spec["field_name"]
        field = existing.get(name)
        if field is None:
            result = feishu_app._request("POST", url, spec, token=tok)
        elif spec == MERGED_PR_FIELD and field.get("type") == 1:
            result = feishu_app._request("PUT", f"{url}/{field['field_id']}", spec, token=tok)
        elif spec["type"] == 3:
            old_options = (field.get("property") or {}).get("options") or []
            old = {option["name"]: option for option in old_options}
            desired = spec["property"]["options"]
            if field["type"] == 3 and [
                {"name": option["name"], "color": option.get("color")} for option in old_options
            ] == desired:
                continue
            # Keep option IDs so a palette update preserves existing selections.
            options = [{**old.get(option["name"], {}), **option} for option in desired]
            result = feishu_app._request("PUT", f"{url}/{field['field_id']}",
                                         {**spec, "property": {"options": options}}, token=tok)
        else:
            continue
        if result.get("code") not in (0, None):
            raise RuntimeError(f"save field {name}: {result.get('code')} {result.get('msg')}")


def find_or_create_table(app_token: str, table_name: str = TABLE_NAME,
                         fields: list | None = None) -> str:
    """按名字找表，没有就按字段规格建；已存在的表补缺失字段。"""
    tok = feishu_app.tenant_token()
    body = feishu_app._request(
        "GET", f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables"
               f"?page_size=100", token=tok)
    if body.get("code") not in (0, None):
        raise RuntimeError(f"list tables: {str(body)[:200]}")
    for t in (body.get("data") or {}).get("items") or []:
        if t.get("name") == table_name:
            tid = str(t["table_id"])
            ensure_columns(app_token, tid, fields or LINK_FIELDS)
            return tid
    created = feishu_app._request(
        "POST", f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables",
        {"table": {"name": table_name, "fields": fields or LINK_FIELDS}}, token=tok)
    if created.get("code") != 0:
        raise RuntimeError(f"create table: {str(created)[:300]}")
    return str((created.get("data") or {}).get("table_id"))


def _norm_field(v):
    """归一化飞书返回的字段值，使指纹比较稳定。

    飞书读回来的文本是 [{"type":"text","text":...}] 段落形态、链接会带
    额外键——和写入时的形态不同。不归一化的话，每轮同步都会把所有行
    "看起来变了"，白白重写整张表。
    """
    if isinstance(v, list):
        if any(isinstance(seg, dict) and seg.get("type") == "url" and seg.get("link") for seg in v):
            return [{name: seg[name] for name in ("type", "text", "link") if name in seg} for seg in v]
        parts = [str(seg.get("text") or "") for seg in v
                 if isinstance(seg, dict) and seg.get("text") is not None]
        return "".join(parts) if parts else v
    if isinstance(v, dict) and "text" in v and "link" in v:
        return {"text": v.get("text") or "", "link": v.get("link") or ""}
    return v


def _key_label(value) -> str:
    if isinstance(value, list):
        return "".join(str(seg.get("text") or "") for seg in value if isinstance(seg, dict))
    return str(value or "")


def record_pages(app_token: str, table_id: str):
    """Yield raw records, including rich text links and blank primary cells."""
    tok = feishu_app.tenant_token()
    params = {"page_size": 500, "text_field_as_array": "true"}
    while True:
        url = (f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}"
               f"/tables/{table_id}/records?{urlencode(params)}")
        body = feishu_app._request("GET", url, token=tok)
        if body.get("code") != 0:
            raise RuntimeError(f"list records: {str(body)[:200]}")
        data = body.get("data") or {}
        yield from data.get("items") or []
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
        if not page_token or page_token == params.get("page_token"):
            raise RuntimeError("Invalid Feishu records page cursor")
        params["page_token"] = page_token


def load_records(app_token: str, table_id: str) -> dict:
    out = {}
    for record in record_pages(app_token, table_id):
        raw = record.get("fields") or {}
        key = _key_label(raw.get("键"))
        if not key:
            continue
        fields = {name: _norm_field(value) for name, value in raw.items()}
        out[key] = {"record_id": str(record["record_id"]), "fields": fields}
    return out


def _fingerprint(fields: dict) -> str:
    return json.dumps(fields, ensure_ascii=False, sort_keys=True, default=str)


def sync_rows(root: Path, rows: list[dict], *, force: bool = False) -> dict:
    """把 PR 行同步进「PR 记录」表。见 sync_table()。"""
    return sync_table(root, rows, table_name=TABLE_NAME, fields=PR_FIELDS,
                      to_fields=row_to_fields, binding_key="pr_table_id",
                      force=force)


def sync_table(root: Path, rows: list[dict], *, table_name: str, fields: list,
               to_fields, binding_key: str, force: bool = False,
               allow_empty: bool = False, record_cache: dict | None = None,
               full_reconcile: bool = True, partial: bool = False) -> dict:
    """把行 upsert 进指定表；表和字段不存在就建。返回计数摘要。

    同一个 base 里可挂多张表（PR 记录 / 仓库池 / 候选池…），每张表用自己的
    binding_key 缓存 table_id。键列恒为"键"（repo#number 或 repo 本身）。
    allow_empty 仅在确认拿到完整快照时启用，空结果也会清理旧行。
    默认保留空结果保护，避免源查询故障清空飞书。
    record_cache 只用于字段固定的业务表，每次全量对账重新分页。
    partial=True 只 upsert 已筛选的指定记录，不删除其余记录。
    """
    binding = load_binding(root)
    app_token = _binding_app_token(root)
    if not app_token:
        raise RuntimeError(
            "no bitable app_token — 设 FEISHU_BITABLE_APP_TOKEN，或把表格链接"
            "里的 token 存进 state/feishu_bitable.json")
    cached_table = binding.get(binding_key) if binding.get("app_token") == app_token else None
    table_id = cached_table or find_or_create_table(
        app_token, table_name, fields)
    # Each table has one writer. Invalidate before a write whose response may
    # be lost, so a retry observes any rows the server actually committed.
    identity = (app_token, table_id)
    cached = record_cache.pop(identity, None) if record_cache is not None else None
    if record_cache is not None:
        record_cache.clear()
    delta = not full_reconcile and cached is not None and cached_table == table_id
    names = {f["field_name"] for f in (fields or [])}
    if not delta:
        if cached_table != table_id:
            save_binding(root, {"app_token": app_token, binding_key: table_id})
        ensure_columns(app_token, table_id, fields or [])
        produced = {name for row in rows[:5] for name in to_fields(row)}
        missing = sorted(produced - names)
        if missing:
            ensure_columns(app_token, table_id, [{"field_name": n, "type": 1} for n in missing])

    def digest(values):
        return hashlib.sha256(_fingerprint(values).encode("utf-8")).digest()

    if delta:
        existing = cached
    elif record_cache is not None:
        # Cached tables have a fixed schema. Keep only IDs and
        # fingerprints while paging the remote snapshot.
        existing = {}
        edge = None
        if table_name in {SCAN_TABLE_NAME, TABLE_NAME}:
            from .edge_reads import edge_read
            edge = edge_read(root, "feishu-record-index", {
                "app_token": app_token, "table_id": table_id, "table_name": table_name},
                feishu_token=feishu_app.tenant_token())
        if edge is not None:
            remote = edge.get("rows")
            if edge.get("complete") is not True or not isinstance(remote, list):
                raise RuntimeError("Cloudflare Feishu record index incomplete")
            for record in remote:
                key, record_id, raw = record.get("key"), record.get("record_id"), record.get("fields")
                if (not isinstance(key, str) or not key or key in existing
                        or not isinstance(record_id, str) or not record_id
                        or not isinstance(raw, dict) or set(raw) != names):
                    raise RuntimeError("Cloudflare Feishu record index invalid")
                existing[key] = (record_id, digest(raw))
        else:
            for record in record_pages(app_token, table_id):
                raw = record.get("fields") or {}
                key = _key_label(raw.get("键"))
                if key:
                    existing[key] = (str(record["record_id"]), digest(
                        {name: _norm_field(raw.get(name)) for name in names}))
    else:
        existing = {key: (value["record_id"], value["fields"])
                    for key, value in load_records(app_token, table_id).items()}

    incoming = set()
    next_cache = {}
    created_digests = {}
    to_create, to_update = [], []
    from .repo_weights import numeric_weight

    repo_sync = table_name == REPO_TABLE_NAME and record_cache is None
    if repo_sync:
        from .repo_weights import save_repo_weights
        from .roster import paused_repos, repo_key, save_paused_repos
        previously_paused = paused_repos(root)
        paused = set()
        weights = {}
    for row in rows:
        values = to_fields(row)
        key = _key_label(values["键"])
        incoming.add(key)
        hit = existing.get(key)
        if repo_sync:
            remote_weight = numeric_weight(hit[1].get("仓库权重")) if hit else None
            weights[repo_key(key)] = values["仓库权重"] if remote_weight is None else remote_weight
            if remote_weight is not None:
                # Leave the editable cell out of updates to other columns.
                values.pop("仓库权重")
            if row.get("pool") == "formal" and values[REPO_PARTICIPATION] == REPO_SCANNING:
                remote_status = hit[1].get(REPO_PARTICIPATION) if hit else None
                if remote_status in (REPO_SCANNING, REPO_TRACK_ONLY):
                    if remote_status == REPO_TRACK_ONLY:
                        paused.add(repo_key(key))
                    # As with weights, a valid selection is owned by the user.
                    values.pop(REPO_PARTICIPATION)
                elif repo_key(key) in previously_paused:
                    paused.add(repo_key(key))
                    values[REPO_PARTICIPATION] = REPO_TRACK_ONLY
        desired = digest(values) if record_cache is not None else _fingerprint(values)
        if hit is None:
            to_create.append({"fields": values})
            if record_cache is not None:
                created_digests[key] = desired
        else:
            record_id, previous = hit
            if record_cache is None:
                previous = {name: previous.get(name) for name in values}
                for name in previous.keys() & {"仓库权重", "已合并 PR", "开放 PR"}:
                    previous[name] = numeric_weight(previous[name])
                previous = _fingerprint(previous)
            else:
                next_cache[key] = (record_id, desired)
            if force or previous != desired:
                to_update.append({"record_id": record_id, "fields": values})

    tok = feishu_app.tenant_token()

    def _post(path, payload, method="POST"):
        body = feishu_app._request(
            method, f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}"
                    f"/tables/{table_id}/{path}", payload, token=tok)
        if body.get("code") not in (0, None):
            raise RuntimeError(f"{path}: {str(body)[:300]}")
        return body

    # 分批：单批 ≤500 条
    for i in range(0, len(to_create), 500):
        body = _post("records/batch_create", {"records": to_create[i:i + 500]})
        if record_cache is not None:
            for record in (body.get("data") or {}).get("records") or []:
                primary = (record.get("fields") or {}).get("键")
                key = _key_label(primary.get("text") if isinstance(primary, dict) else primary)
                if key in created_digests and record.get("record_id"):
                    next_cache[key] = (str(record["record_id"]), created_digests[key])
    for i in range(0, len(to_update), 500):
        _post("records/batch_update", {"records": to_update[i:i + 500]})

    # 剔除：口径外的记录（closed 未合并 / 自有仓库 / optica）从表里删掉。
    # 只在拿到非空行集时执行——GitHub 全挂时 rows 为空，那不能当"全部剔除"。
    pruned = 0
    if partial:
        if record_cache is not None and next_cache.keys() == incoming:
            existing.update(next_cache)
            record_cache[identity] = existing
    elif rows or allow_empty:
        stale = [record_id for key, (record_id, _) in existing.items() if key not in incoming]
        for i in range(0, len(stale), 500):
            _post("records/batch_delete", {"records": stale[i:i + 500]})
        pruned = len(stale)
        if record_cache is not None and next_cache.keys() == incoming:
            record_cache[identity] = next_cache

    if repo_sync and not partial and (rows or allow_empty):
        save_repo_weights(root, weights)
        save_paused_repos(root, paused)

    return {"created": len(to_create), "updated": len(to_update),
            "skipped": len(rows) - len(to_create) - len(to_update),
            "pruned": pruned}
