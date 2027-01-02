from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import os
import plistlib
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.modules.pools.schemas import POOL_STATUS_EXHAUSTED, POOL_STATUS_OK, PoolSummary, PoolWindow
from app.modules.pools.seat_quota import parse_seat_timestamp

GROK_POOL_ID = "grok"
POOL_SOURCE_GROK_VENDOR = "grok_vendor"
POOL_SOURCE_GROK_VENDOR_STALE = "grok_vendor_stale"
USAGE_ENDPOINT = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetSandUsageStatus"
XAI_BILLING_ENDPOINT = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
APP_DATA_DIR = Path.home() / "Library/Application Support/Grok Bot"
APP_INFO_PLIST = Path("/Applications/Grok Bot.app/Contents/Info.plist")
_STALE_AFTER = timedelta(minutes=15)
_TRUSTED_CURSOR_DOMAINS = ("cursor.sh", "cursor.com")
_TRUSTED_XAI_DOMAINS = ("x.ai", "grok.com")
_PROBE_ERRORS = (
    urllib.error.HTTPError,
    urllib.error.URLError,
    http.client.HTTPException,
    TimeoutError,
    OSError,
    ValueError,
)


class CredentialError(Exception):
    pass


def grok_usage_path() -> Path:
    configured = os.environ.get("AGENT_LB_GROK_USAGE")
    return Path(configured).expanduser() if configured else Path.home() / ".agent-lb" / "seats" / "grok.json"


def grok_cli_auth_path() -> Path:
    configured = os.environ.get("AGENT_LB_GROK_AUTH")
    return Path(configured).expanduser() if configured else Path.home() / ".grok" / "auth.json"


def _seat_home() -> Path:
    return Path(os.environ.get("SEAT_HOME") or Path.home() / ".agent-lb" / "seats").expanduser()


def cursor_seat_accounts() -> list[dict[str, Any]]:
    try:
        document = json.loads((_seat_home() / "accounts.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    accounts = document.get("accounts") if isinstance(document, dict) else None
    return [
        account
        for account in accounts or []
        if isinstance(account, dict) and account.get("vendor") == "cursor" and account.get("enabled", True) is not False
    ]


def _is_ultra(account: dict[str, Any]) -> bool:
    return "ultra" in f"{account.get('tier') or ''} {account.get('plan') or ''}".lower()


def _keychain(service: str, account: str | None = None) -> str:
    command = ["/usr/bin/security", "find-generic-password", "-w", "-s", service]
    if account:
        command += ["-a", account]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        raise CredentialError(service) from None
    if result.returncode or not result.stdout.strip():
        raise CredentialError(service)
    return result.stdout.strip()


def _seat_credential(account: dict[str, Any]) -> tuple[str, str]:
    if account.get("auth") == "api-key":
        key_file = Path(str(account.get("key_file") or "")).expanduser()
        try:
            value = key_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise CredentialError("key_file") from None
        if not value:
            raise CredentialError("key_file")
        return value, f"seat:{account.get('id')}:key_file"
    return _keychain("cursor-access-token", "cursor-user"), f"seat:{account.get('id')}:keychain"


def _decrypt(value: str, password: str) -> str:
    raw = base64.b64decode(value)
    if raw[:3] != b"v10":
        raise ValueError("unsupported Grok Bot safe storage format")
    key = hashlib.pbkdf2_hmac("sha1", password.encode(), b"saltysalt", 1003, 16)
    decryptor = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).decryptor()
    padded = decryptor.update(raw[3:]) + decryptor.finalize()
    return padded[: -padded[-1]].decode()


def _app_credential() -> tuple[str, str | None]:
    try:
        stored = json.loads((APP_DATA_DIR / "sand-secrets.json").read_text(encoding="utf-8"))
        accounts = json.loads(stored.get("cursor-accounts") or "null") or {}
        active = (accounts.get("accounts") or {}).get(accounts.get("active"))
    except (OSError, json.JSONDecodeError, AttributeError):
        raise CredentialError("grok_bot_app") from None
    if not isinstance(active, dict) or not active.get("cursor-access-token"):
        raise CredentialError("grok_bot_app")
    password = _keychain("Grok Bot Safe Storage")
    team = active.get("cursor-selected-team-id")
    return _decrypt(active["cursor-access-token"], password), _decrypt(team, password) if team else None


def _app_version() -> str:
    try:
        return str(plistlib.loads(APP_INFO_PLIST.read_bytes())["CFBundleShortVersionString"])
    except (OSError, KeyError, plistlib.InvalidFileException):
        return "0.20.0"


def _is_trusted_https_url(url: str, domains: tuple[str, ...]) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    return parsed.scheme == "https" and any(host == domain or host.endswith(f".{domain}") for domain in domains)


def _is_numeric_percent(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _normalize_plan_label(raw: Any) -> str:
    if not isinstance(raw, str):
        return "Grok Build"
    cleaned = raw.strip()
    if not cleaned or cleaned.startswith("USAGE_PERIOD_TYPE_"):
        return "Grok Build"
    return cleaned


def _grok_cli_credentials() -> list[tuple[str, str, str]]:
    try:
        document = json.loads(grok_cli_auth_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(document, dict):
        return []
    results: list[tuple[str, str, str]] = []
    cursor_entry = document.get("cursor::session")
    if isinstance(cursor_entry, dict) and cursor_entry.get("auth_mode") != "api_key":
        token = str(cursor_entry.get("key") or cursor_entry.get("access_token") or "").strip()
        if token:
            origin = str(cursor_entry.get("api_origin") or "").strip().rstrip("/")
            if not origin:
                results.append(("cursor", token, USAGE_ENDPOINT))
            elif _is_trusted_https_url(origin, _TRUSTED_CURSOR_DOMAINS):
                results.append(("cursor", token, f"{origin}/aiserver.v1.DashboardService/GetSandUsageStatus"))
    for key_name, entry in document.items():
        if key_name == "cursor::session" or not isinstance(entry, dict) or entry.get("auth_mode") == "api_key":
            continue
        token = str(entry.get("key") or entry.get("access_token") or "").strip()
        if not token:
            continue
        issuer = str(entry.get("oidc_issuer") or "").strip()
        key_prefix = str(key_name).split("::", 1)[0].strip()
        if _is_trusted_https_url(issuer, _TRUSTED_XAI_DOMAINS) or _is_trusted_https_url(
            key_prefix, _TRUSTED_XAI_DOMAINS
        ):
            results.append(("xai", token, XAI_BILLING_ENDPOINT))
    return results


def _post(token: str, team: str | None, *, endpoint: str = USAGE_ENDPOINT) -> dict[str, Any]:
    headers = {
        "content-type": "application/json",
        "connect-protocol-version": "1",
        "authorization": "Bearer " + token,
        "x-cursor-client-type": "sand",
        "x-cursor-client-version": _app_version(),
        "x-sand-box-namespace": "prod",
    }
    if team:
        headers["x-cursor-team-id"] = team
    request = urllib.request.Request(endpoint, data=b"{}", headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=15) as response:
        body = json.load(response)
    return body if isinstance(body, dict) else {}


def _get_xai_billing(token: str, *, endpoint: str = XAI_BILLING_ENDPOINT) -> dict[str, Any]:
    headers = {
        "accept": "application/json",
        "authorization": "Bearer " + token,
    }
    request = urllib.request.Request(endpoint, headers=headers, method="GET")
    with urllib.request.urlopen(request, timeout=15) as response:
        body = json.load(response)
    return body if isinstance(body, dict) else {}


def fetch_grok_usage() -> tuple[dict[str, Any], str]:
    failure: Exception = CredentialError("no_credential")
    probe_now = datetime.now(timezone.utc)
    for kind, token, endpoint in _grok_cli_credentials():
        try:
            source = "grok_cli:xai" if kind == "xai" else "grok_cli:cursor"
            body = (
                _get_xai_billing(token, endpoint=endpoint) if kind == "xai" else _post(token, None, endpoint=endpoint)
            )
            usage_reading(body, probe_now, source)
            return body, source
        except (CredentialError, *_PROBE_ERRORS) as exc:
            failure = exc
    for account in cursor_seat_accounts():
        try:
            token, source = _seat_credential(account)
            body = _post(token, None)
            usage_reading(body, probe_now, source)
            return body, source
        except (CredentialError, *_PROBE_ERRORS) as exc:
            failure = exc
    try:
        token, team = _app_credential()
        body = _post(token, team)
        usage_reading(body, probe_now, "grok_bot_app")
        return body, "grok_bot_app"
    except (CredentialError, *_PROBE_ERRORS) as exc:
        if isinstance(failure, CredentialError) and str(failure) == "no_credential":
            raise exc from None
        raise failure from None


def usage_reading(body: dict[str, Any], observed_at: datetime, source: str) -> dict[str, Any]:
    config = body.get("config") if isinstance(body.get("config"), dict) else None
    if source.startswith("grok_cli:xai") or "creditUsagePercent" in body or (config and "creditUsagePercent" in config):
        section = config if isinstance(config, dict) else body
        percent = section.get("creditUsagePercent")
        if not _is_numeric_percent(percent):
            raise ValueError("missing_usage_percent")
        period = section.get("currentPeriod") if isinstance(section.get("currentPeriod"), dict) else {}
        used = float(percent)
        return {
            "observedAt": observed_at.isoformat(),
            "credentialSource": source,
            "usedPercent": used,
            "resetsAt": period.get("end"),
            "periodStart": period.get("start"),
            "hasAvailableUsage": used < 100.0,
            "plan": _normalize_plan_label(section.get("planName") or section.get("plan") or period.get("type")),
            "cursorPlan": None,
            "pooledEnterprise": False,
        }
    percent = body.get("usagePercent")
    pooled = body.get("usesPooledEnterpriseAllowance") is True
    has_percent = _is_numeric_percent(percent)
    if not has_percent and not (pooled and isinstance(body.get("hasAvailableUsage"), bool)):
        raise ValueError("missing_usage_percent")
    return {
        "observedAt": observed_at.isoformat(),
        "credentialSource": source,
        "usedPercent": float(percent) if has_percent and not pooled else None,
        "resetsAt": body.get("nextResetTimestampUtc"),
        "periodStart": body.get("currentPeriodStart"),
        "hasAvailableUsage": body.get("hasAvailableUsage"),
        "plan": _normalize_plan_label(body.get("grokPlanLabel")),
        "cursorPlan": body.get("cursorPlanName"),
        "pooledEnterprise": pooled,
    }


def write_reading(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def collect_grok_usage(path: Path | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    target = path or grok_usage_path()
    current = now or datetime.now(timezone.utc)
    try:
        body, source = fetch_grok_usage()
        reading = usage_reading(body, current, source)
    except (OSError, ValueError, CredentialError, subprocess.SubprocessError, http.client.HTTPException) as exc:
        try:
            previous = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            previous = {}
        reading = {
            **(previous if isinstance(previous, dict) else {}),
            "lastError": {"kind": type(exc).__name__, "at": current.isoformat()},
        }
    write_reading(target, reading)
    return reading


def grok_pool(path: Path | None = None, *, now: datetime | None = None) -> PoolSummary | None:
    current = now or datetime.now(timezone.utc)
    try:
        reading = json.loads((path or grok_usage_path()).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(reading, dict):
        return None
    observed = parse_seat_timestamp(reading.get("observedAt"))
    resets = parse_seat_timestamp(reading.get("resetsAt"))
    used = reading.get("usedPercent")
    measured = isinstance(used, (int, float)) and observed is not None
    remaining = max(0.0, 100.0 - used) if measured else None
    exhausted = reading.get("hasAvailableUsage") is False or (
        measured and used >= 100 and (resets is None or resets > current)
    )
    stale = observed is None or current - observed > _STALE_AFTER
    error = reading.get("lastError") if isinstance(reading.get("lastError"), dict) else {}
    ultra = sum(1 for account in cursor_seat_accounts() if _is_ultra(account)) or 1
    windows = (
        [
            PoolWindow(
                id="grok-weekly",
                kind="weekly",
                label=f"Grok · {reading.get('plan') or 'subscription'}",
                used_percent=used,
                remaining_percent=remaining,
                resets_at=resets,
                measured_accounts=1,
                source="vendor",
            )
        ]
        if measured
        else []
    )
    return PoolSummary(
        id=GROK_POOL_ID,
        provider=GROK_POOL_ID,
        kind="cli_seat",
        accounts=ultra,
        eligible_accounts=0 if exhausted else ultra,
        headroom_percent=remaining,
        aggregate_remaining_percent=remaining,
        weekly_remaining_percent=remaining,
        weekly_reset_at=resets,
        reset_at=resets,
        window_label="week",
        status=POOL_STATUS_EXHAUSTED if exhausted else POOL_STATUS_OK,
        source=POOL_SOURCE_GROK_VENDOR_STALE if stale else POOL_SOURCE_GROK_VENDOR,
        windows=windows,
        quota_source="vendor" if measured else "unavailable",
        unavailable_reason=None if measured else error.get("kind") or "not_reported",
        percent_used=used if measured else None,
        percent_source="vendor" if measured else None,
    )


if __name__ == "__main__":
    collect_grok_usage()
    pool = grok_pool()
    print(json.dumps(pool.model_dump(mode="json", by_alias=True) if pool else None, indent=2))
