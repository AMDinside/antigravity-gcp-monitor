"""Thread-safe persistent settings, multi-profile registry, and history storage."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("gcp-monitor.settings")

PLUGIN_ROOT = Path(__file__).resolve().parent.parent

ALLOWED_POLL_INTERVALS = (15, 30, 60, 0)
DEFAULT_POLL_INTERVAL = 30
DEFAULT_ZONE = "us-central1-a"
DEFAULT_PRESET = "cpu-render-8"
DEFAULT_CREDIT_TOTAL_USD = 300.0
DEFAULT_CREDIT_DAYS = 90
DEFAULT_IDLE_ALERT_MINUTES = 20
MAX_IDLE_ALERT_MINUTES = 240
DEFAULT_LOW_CREDIT_THRESHOLD_USD = 30.0
MAX_LOW_CREDIT_THRESHOLD_USD = 5000.0
DEFAULT_CONSOLE_HISTORY_LIMIT = 15
MIN_CONSOLE_HISTORY_LIMIT = 1
MAX_CONSOLE_HISTORY_LIMIT = 50
DEFAULT_MAX_RUN_MINUTES = 180
MAX_ACCOUNT_LABEL_LEN = 40

_DEFAULT_DATA_DIR = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "gcp-monitor"
_data_dir_lock = threading.Lock()
_settings_lock = threading.Lock()
_history_lock = threading.Lock()
_data_dir: Path = Path(os.environ.get("GCP_MONITOR_DATA_DIR", str(_DEFAULT_DATA_DIR)))


def set_data_dir(path: str | Path) -> Path:
    global _data_dir
    with _data_dir_lock:
        _data_dir = Path(path).expanduser().resolve()
        _data_dir.mkdir(parents=True, exist_ok=True)
        return _data_dir


def get_data_dir() -> Path:
    with _data_dir_lock:
        _data_dir.mkdir(parents=True, exist_ok=True)
        return _data_dir


def _settings_path() -> Path:
    return get_data_dir() / "settings.json"


def _history_path() -> Path:
    return get_data_dir() / "console_history.json"


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp.{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _default_expiry_iso() -> str:
    return (datetime.now(timezone.utc) + timedelta(days=DEFAULT_CREDIT_DAYS)).date().isoformat()


def _default_settings() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "active_account_id": None,
        "accounts": {},
        "preferences": {
            "poll_interval_seconds": DEFAULT_POLL_INTERVAL,
            "default_zone": DEFAULT_ZONE,
            "default_preset": DEFAULT_PRESET,
            "default_spot": True,
            "default_max_run_minutes": DEFAULT_MAX_RUN_MINUTES,
            "idle_alert_minutes": DEFAULT_IDLE_ALERT_MINUTES,
            "low_credit_threshold_usd": DEFAULT_LOW_CREDIT_THRESHOLD_USD,
            "console_history_limit": DEFAULT_CONSOLE_HISTORY_LIMIT,
        },
        "specs_cache": {},
        "gcs_mounts": {},
    }


def _default_account_bucket(account_id: str, email: str = "", auth_type: str = "") -> dict[str, Any]:
    return {
        "id": account_id,
        "email": email,
        "label": "",
        "auth_type": auth_type,
        "project_id": "",
        "zone": DEFAULT_ZONE,
        "currency": "USD",
        "fx_rate_per_usd": 0.0,
        "credit_total": DEFAULT_CREDIT_TOTAL_USD,
        "credit_total_usd": DEFAULT_CREDIT_TOTAL_USD,
        "credit_expiry_date": _default_expiry_iso(),
        "manual_spent_offset": 0.0,
        "manual_spent_offset_usd": 0.0,
        "tracked_spent": 0.0,
        "tracked_spent_usd": 0.0,
        "local_burn_events": [],
        "bigquery_export_table": "",
        "bq_resolved_table": "",
        "bq_synced_spent": 0.0,
        "bq_latest_usage_time": None,
        "bq_last_synced_at": None,
        "bq_last_error": "",
        "last_meter_timestamp": None,
        "last_meter_rate_hourly": 0.0,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def normalize_account_id(raw: Optional[str]) -> str:
    text = (raw or "").strip()
    return re.sub(r"[^a-zA-Z0-9_.@-]+", "_", text)


def load_settings() -> dict[str, Any]:
    with _settings_lock:
        path = _settings_path()
        base = _default_settings()
        if not path.exists():
            return base
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return base
        except Exception as exc:
            logger.warning("Failed reading settings.json, using defaults: %s", exc)
            return base

        merged = _default_settings()
        merged["active_account_id"] = raw.get("active_account_id")
        if isinstance(raw.get("accounts"), dict):
            merged["accounts"] = raw["accounts"]
        if isinstance(raw.get("preferences"), dict):
            merged["preferences"].update(raw["preferences"])
        if isinstance(raw.get("specs_cache"), dict):
            merged["specs_cache"] = raw["specs_cache"]
        if isinstance(raw.get("gcs_mounts"), dict):
            merged["gcs_mounts"] = raw["gcs_mounts"]
        return merged


def save_settings(data: dict[str, Any]) -> None:
    with _settings_lock:
        _atomic_write_json(_settings_path(), data)


def update_settings(mutator: Any) -> dict[str, Any]:
    with _settings_lock:
        path = _settings_path()
        data = _default_settings()
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data["active_account_id"] = raw.get("active_account_id")
                    if isinstance(raw.get("accounts"), dict):
                        data["accounts"] = raw["accounts"]
                    if isinstance(raw.get("preferences"), dict):
                        data["preferences"].update(raw["preferences"])
                    if isinstance(raw.get("specs_cache"), dict):
                        data["specs_cache"] = raw["specs_cache"]
                    if isinstance(raw.get("gcs_mounts"), dict):
                        data["gcs_mounts"] = raw["gcs_mounts"]
            except Exception as exc:
                logger.warning("Failed reading settings during update: %s", exc)
        result = mutator(data)
        if isinstance(result, dict):
            data = result
        _atomic_write_json(path, data)
        return data


def get_active_account_id(settings: dict[str, Any]) -> Optional[str]:
    aid = settings.get("active_account_id")
    accounts = settings.get("accounts") or {}
    if aid and aid in accounts:
        return str(aid)
    if accounts:
        return str(next(iter(accounts)))
    return None


def resolve_account_id(settings: dict[str, Any], account: str = "") -> Optional[str]:
    accounts = settings.get("accounts") or {}
    query = (account or "").strip()
    if not query:
        return get_active_account_id(settings)
    if query in accounts:
        return query
    q_lower = query.lower()
    for aid, bucket in accounts.items():
        if str(bucket.get("email") or "").lower() == q_lower:
            return str(aid)
        if str(bucket.get("label") or "").strip().lower() == q_lower:
            return str(aid)
        if str(bucket.get("project_id") or "").strip().lower() == q_lower:
            return str(aid)
    return None


def get_account_settings(settings: dict[str, Any], account_id: Optional[str]) -> dict[str, Any]:
    accounts = settings.get("accounts") or {}
    if account_id and account_id in accounts and isinstance(accounts[account_id], dict):
        bucket = _default_account_bucket(account_id)
        bucket.update(accounts[account_id])
        return bucket
    return _default_account_bucket(account_id or "default")


def ensure_account_entry(
    account_id: str,
    email: str = "",
    auth_type: str = "",
    project_id: str = "",
    make_active: bool = True,
) -> dict[str, Any]:
    norm = normalize_account_id(account_id)
    if not norm:
        raise ValueError("account_id cannot be empty")

    def _mutate(s: dict[str, Any]) -> dict[str, Any]:
        accounts = s.setdefault("accounts", {})
        bucket = accounts.get(norm)
        if not isinstance(bucket, dict):
            bucket = _default_account_bucket(norm, email=email, auth_type=auth_type)
            accounts[norm] = bucket
        if email:
            bucket["email"] = email
        if auth_type:
            bucket["auth_type"] = auth_type
        if project_id and not bucket.get("project_id"):
            bucket["project_id"] = project_id
        if make_active or not s.get("active_account_id"):
            s["active_account_id"] = norm
        return s

    return update_settings(_mutate)


def list_registered_accounts(settings: dict[str, Any]) -> list[dict[str, Any]]:
    accounts = settings.get("accounts") or {}
    out: list[dict[str, Any]] = []
    for aid, bucket in accounts.items():
        if not isinstance(bucket, dict):
            continue
        out.append(
            {
                "id": str(aid),
                "email": str(bucket.get("email") or ""),
                "label": str(bucket.get("label") or ""),
                "auth_type": str(bucket.get("auth_type") or ""),
                "project_id": str(bucket.get("project_id") or ""),
                "zone": str(bucket.get("zone") or DEFAULT_ZONE),
            }
        )
    return out


def collect_preferences(settings: dict[str, Any]) -> dict[str, Any]:
    prefs = dict(_default_settings()["preferences"])
    prefs.update(settings.get("preferences") or {})
    poll = int(prefs.get("poll_interval_seconds", DEFAULT_POLL_INTERVAL))
    if poll not in ALLOWED_POLL_INTERVALS:
        poll = DEFAULT_POLL_INTERVAL
    prefs["poll_interval_seconds"] = poll
    prefs["idle_alert_minutes"] = max(
        0, min(MAX_IDLE_ALERT_MINUTES, int(prefs.get("idle_alert_minutes", DEFAULT_IDLE_ALERT_MINUTES)))
    )
    prefs["low_credit_threshold_usd"] = max(
        0.0,
        min(
            MAX_LOW_CREDIT_THRESHOLD_USD,
            float(prefs.get("low_credit_threshold_usd", DEFAULT_LOW_CREDIT_THRESHOLD_USD)),
        ),
    )
    prefs["console_history_limit"] = max(
        MIN_CONSOLE_HISTORY_LIMIT,
        min(
            MAX_CONSOLE_HISTORY_LIMIT,
            int(prefs.get("console_history_limit", DEFAULT_CONSOLE_HISTORY_LIMIT)),
        ),
    )
    prefs["default_spot"] = bool(prefs.get("default_spot", True))
    prefs["default_max_run_minutes"] = max(
        0, min(1440, int(prefs.get("default_max_run_minutes", DEFAULT_MAX_RUN_MINUTES)))
    )
    return prefs


def get_console_history(limit: Optional[int] = None) -> list[dict[str, Any]]:
    with _history_lock:
        path = _history_path()
        if not path.exists():
            return []
        try:
            items = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                return []
        except Exception:
            return []
        if limit is not None and limit > 0:
            return items[:limit]
        return items


def append_console_history(entry: dict[str, Any]) -> list[dict[str, Any]]:
    prefs = collect_preferences(load_settings())
    cap = prefs["console_history_limit"]
    with _history_lock:
        path = _history_path()
        items: list[dict[str, Any]] = []
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    items = loaded
            except Exception:
                items = []
        items.insert(0, entry)
        items = items[:cap]
        _atomic_write_json(path, items)
        return items


def clear_console_history() -> None:
    with _history_lock:
        path = _history_path()
        if path.exists():
            _atomic_write_json(path, [])
