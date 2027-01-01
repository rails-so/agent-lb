from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.modules.pools.grok_weekly import (
    _grok_cli_credentials,
    _is_trusted_https_url,
    collect_grok_usage,
    grok_pool,
    usage_reading,
)


def test_grok_weekly_s11_and_malformed_url_handling(tmp_path, monkeypatch):
    now = datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="missing_usage_percent"):
        usage_reading({}, now, "grok_cli:xai")
    assert not _is_trusted_https_url("https://[::1", ("x.ai", "grok.com"))

    auth_file = tmp_path / "auth.json"
    original_auth = json.dumps(
        {
            "cursor::session": {"key": "tok-bad", "api_origin": "https://[::1"},
            "https://[::1::session": {"key": "tok-bad2", "oidc_issuer": "https://[::1"},
            "https://accounts.x.ai::session": {"key": "tok-ok", "oidc_issuer": "https://accounts.x.ai"},
        }
    )
    auth_file.write_text(original_auth, encoding="utf-8")
    usage_file = tmp_path / "grok.json"
    good_reading = {
        "observedAt": now.isoformat(),
        "credentialSource": "grok_cli:xai",
        "usedPercent": 100.0,
        "resetsAt": (now + timedelta(days=2)).isoformat(),
        "hasAvailableUsage": False,
        "plan": "SuperGrok",
    }
    usage_file.write_text(json.dumps(good_reading), encoding="utf-8")
    monkeypatch.setenv("AGENT_LB_GROK_AUTH", str(auth_file))
    monkeypatch.setenv("AGENT_LB_GROK_USAGE", str(usage_file))
    monkeypatch.setenv("SEAT_HOME", str(tmp_path / "empty-seats"))

    creds = _grok_cli_credentials()
    assert len(creds) == 1
    assert creds[0][0] == "xai"
    assert creds[0][1] == "tok-ok"
    assert auth_file.read_text(encoding="utf-8") == original_auth

    auth_file.write_text("{}", encoding="utf-8")
    preserved = collect_grok_usage(usage_file, now=now)
    assert preserved["usedPercent"] == 100.0
    assert preserved["hasAvailableUsage"] is False
    assert "lastError" in preserved
    assert "tok-ok" not in json.dumps(preserved)
    pool = grok_pool(usage_file, now=now)
    assert pool is not None
    assert pool.status == "exhausted"
    assert pool.eligible_accounts == 0
