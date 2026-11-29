"""Trusted OpenCode smoke test with no checked-out target repository."""

import json
import os
import tempfile
from hashlib import sha256
from pathlib import Path

from scout_v2.console_models import OPENAI_BASE, openai_profile_error
from scout_v2.schemas import Job
from scout_v2.workers.opencode_client import OpenCodeClient
from scout_v2.workers.repair import _ensure_opencode_auth

MARKER = "OSSCOUT_OPENAI_SMOKE_OK"


def check_profile():
    key = os.environ.get("OPENCODE_API_KEY", "")
    model = os.environ["VALIDATE_MODEL"]
    variant = os.environ["VALIDATE_VARIANT"]
    fingerprint = os.environ["VALIDATE_KEY_SHA256"]
    if not key or sha256(key.encode()).hexdigest() != fingerprint:
        return "credential_changed"
    if openai_profile_error({"opencode_openai_base": OPENAI_BASE, "opencode_openai_key": key,
                             "opencode_openai_model": model, "opencode_openai_variant": variant}):
        return "model"
    selector = f"openai/{model}" + (f"#{variant}" if variant else "")
    auth = Path.home() / ".local/share/opencode/auth.json"
    try:
        _ensure_opencode_auth(Job(model=selector, opencode_key_sha256=fingerprint))
        with tempfile.TemporaryDirectory() as workdir:
            client = OpenCodeClient(timeout_seconds=100, workdir=Path(workdir), json_events=True, read_only=True)
            ok, output = client.run(selector, f"Reply with exactly {MARKER} and nothing else.")
    except (OSError, RuntimeError):
        return "transport"
    finally:
        auth.unlink(missing_ok=True)
    if ok and output.strip() == MARKER:
        return "ok"
    output = output.lower()
    for reason, signals in (
        ("region", ("unsupported_country_region_territory", "unsupported country", "territory not supported")),
        ("invalid_api_key", ("401", "invalid_api_key", "incorrect api key")),
        ("model", ("model_not_found", "modelnotfound", "does not have access")),
        ("forbidden", ("403", "request_forbidden", "permission denied")),
        ("quota", ("429", "insufficient_quota", "rate_limit_exceeded")),
        ("transport", ("timed out", "timeout", "fetch failed", "connection reset")),
    ):
        if any(signal in output for signal in signals):
            return reason
    return "response"


if __name__ == "__main__":
    reason = check_profile()
    Path(os.environ["VALIDATE_RESULT"]).write_text(json.dumps({"reason": reason}), encoding="utf-8")
    print(f"OpenAI profile validation: {reason}")
    raise SystemExit(0 if reason == "ok" else 1)
