"""Multi-currency welcome-credit balance tracking, expiry countdown, burn metering & BigQuery sync."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Optional

from pricing import CURRENCIES, convert_usd, get_currency_meta
from settings import get_account_settings, load_settings, update_settings


def _parse_iso(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _account_currency_and_fx(bucket: dict[str, Any]) -> tuple[str, float, dict[str, Any]]:
    code = str(bucket.get("currency") or "USD").strip().upper()
    custom_fx = float(bucket.get("fx_rate_per_usd") or 0.0)
    meta = get_currency_meta(code, custom_fx if custom_fx > 0 else None)
    return str(meta["code"]), float(meta["fx_per_usd"]), meta


def meter_active_burn(
    account_id: Optional[str],
    current_rate_hourly_usd: float,
    now: Optional[datetime] = None,
) -> tuple[dict[str, Any], float]:
    """Accumulate estimated spend (in account currency) since the last meter sample."""
    ts = now or datetime.now(timezone.utc)
    if not account_id:
        return load_settings(), 0.0

    delta_holder = [0.0]

    def _mutate(s: dict[str, Any]) -> dict[str, Any]:
        accounts = s.setdefault("accounts", {})
        bucket = accounts.get(account_id)
        if not isinstance(bucket, dict):
            return s
        _, fx_rate, _ = _account_currency_and_fx(bucket)
        last_ts_raw = bucket.get("last_meter_timestamp")
        last_rate_usd = float(bucket.get("last_meter_rate_hourly") or 0.0)
        if last_ts_raw and last_rate_usd > 0:
            last_dt = _parse_iso(str(last_ts_raw))
            if last_dt is not None:
                elapsed_hours = max(0.0, (ts - last_dt).total_seconds() / 3600.0)
                elapsed_hours = min(elapsed_hours, 12.0)
                delta_usd = elapsed_hours * last_rate_usd
                delta_local = round(delta_usd * fx_rate, 5)
                if delta_local > 0:
                    prev_local = float(
                        bucket.get("tracked_spent")
                        if bucket.get("tracked_spent") is not None
                        else (bucket.get("tracked_spent_usd") or 0.0)
                    )
                    bucket["tracked_spent"] = round(prev_local + delta_local, 4)
                    bucket["tracked_spent_usd"] = round(
                        float(bucket.get("tracked_spent_usd") or 0.0) + delta_usd, 4
                    )
                    events = list(bucket.get("local_burn_events") or [])
                    events.append({"ts": ts.isoformat(), "amount": delta_local})
                    bucket["local_burn_events"] = events[-300:]
                    delta_holder[0] = delta_local
        bucket["last_meter_timestamp"] = ts.isoformat()
        bucket["last_meter_rate_hourly"] = round(max(0.0, float(current_rate_hourly_usd)), 4)
        return s

    updated = update_settings(_mutate)
    return updated, delta_holder[0]


def apply_bigquery_sync(
    account_id: str,
    sync_result: dict[str, Any],
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Persist BigQuery Billing Export sync results and prune covered local burn events."""
    ts = now or datetime.now(timezone.utc)

    def _mutate(s: dict[str, Any]) -> dict[str, Any]:
        bucket = s.setdefault("accounts", {}).get(account_id)
        if not isinstance(bucket, dict):
            return s
        bq_curr = str(sync_result.get("currency") or "").strip().upper()
        if bq_curr and bq_curr in CURRENCIES:
            old_curr = str(bucket.get("currency") or "USD").upper()
            if old_curr != bq_curr:
                bucket["currency"] = bq_curr
                # If credit_total was still the untouched old default, switch to new currency default
                curr_total = float(
                    bucket.get("credit_total")
                    if bucket.get("credit_total") is not None
                    else (bucket.get("credit_total_usd") or 300.0)
                )
                old_default = float(CURRENCIES.get(old_curr, {}).get("default_credit", 300.0))
                if abs(curr_total - old_default) < 1e-6:
                    bucket["credit_total"] = float(CURRENCIES[bq_curr]["default_credit"])

        bucket["bq_resolved_table"] = str(sync_result.get("resolved_table") or "")
        bucket["bq_synced_spent"] = round(float(sync_result.get("promo_spent") or 0.0), 4)
        bucket["bq_latest_usage_time"] = sync_result.get("latest_usage_time")
        bucket["bq_last_synced_at"] = ts.isoformat()
        bucket["bq_last_error"] = ""

        cutoff = _parse_iso(sync_result.get("latest_usage_time"))
        events = list(bucket.get("local_burn_events") or [])
        if cutoff is not None:
            kept = []
            for ev in events:
                ev_dt = _parse_iso(ev.get("ts"))
                if ev_dt is not None and ev_dt > cutoff:
                    kept.append(ev)
            bucket["local_burn_events"] = kept[-300:]
        else:
            bucket["local_burn_events"] = []
        return s

    return update_settings(_mutate)


def record_bigquery_error(account_id: str, error_msg: str) -> dict[str, Any]:
    def _mutate(s: dict[str, Any]) -> dict[str, Any]:
        bucket = s.setdefault("accounts", {}).get(account_id)
        if isinstance(bucket, dict):
            bucket["bq_last_error"] = error_msg[:400]
            bucket["bq_last_synced_at"] = datetime.now(timezone.utc).isoformat()
        return s

    return update_settings(_mutate)


def compute_credit_summary(
    settings: dict[str, Any],
    account_id: Optional[str],
    live_hourly_rate_usd: float = 0.0,
    today: Optional[date] = None,
) -> dict[str, Any]:
    """Compute welcome-credit remaining balance, expiry countdown, and daily budget in account currency."""
    acct = get_account_settings(settings, account_id)
    code, fx_rate, meta = _account_currency_and_fx(acct)
    decimals = int(meta["decimals"])
    symbol = str(meta["symbol"])

    def _fmt(val: float) -> float:
        return round(val, decimals)

    raw_total = acct.get("credit_total")
    if raw_total is None:
        raw_total = acct.get("credit_total_usd")
    total = _fmt(max(0.0, float(raw_total if raw_total is not None else meta["default_credit"])))

    raw_offset = acct.get("manual_spent_offset")
    if raw_offset is None:
        raw_offset = acct.get("manual_spent_offset_usd")
    manual_offset = _fmt(max(0.0, float(raw_offset or 0.0)))

    bq_table = str(acct.get("bigquery_export_table") or "").strip()
    bq_synced = float(acct.get("bq_synced_spent") or 0.0)
    has_bq_sync = bool(bq_table and acct.get("bq_last_synced_at") and not acct.get("bq_last_error"))

    if has_bq_sync:
        cutoff = _parse_iso(acct.get("bq_latest_usage_time"))
        events = list(acct.get("local_burn_events") or [])
        local_after_bq = 0.0
        for ev in events:
            ev_dt = _parse_iso(ev.get("ts"))
            if cutoff is None or (ev_dt is not None and ev_dt > cutoff):
                local_after_bq += float(ev.get("amount") or 0.0)
        tracked_spent = local_after_bq
        total_spent = _fmt(manual_offset + bq_synced + local_after_bq)
    else:
        raw_tracked = acct.get("tracked_spent")
        if raw_tracked is None:
            raw_tracked = acct.get("tracked_spent_usd")
        tracked_spent = float(raw_tracked or 0.0)
        total_spent = _fmt(manual_offset + tracked_spent)

    remaining = _fmt(max(0.0, total - total_spent))

    expiry_str = str(acct.get("credit_expiry_date") or "").strip()
    ref_today = today or datetime.now(timezone.utc).date()
    days_left: Optional[int] = None
    expired = False
    if expiry_str:
        try:
            exp_date = date.fromisoformat(expiry_str)
            days_left = (exp_date - ref_today).days
            expired = days_left < 0
        except ValueError:
            expiry_str = ""

    daily_budget = None
    if days_left is not None and days_left > 0 and remaining > 0:
        daily_budget = _fmt(remaining / days_left)
    elif days_left == 0 and remaining > 0:
        daily_budget = remaining

    hourly_local = convert_usd(live_hourly_rate_usd, code, fx_rate)
    est_hours_left = (
        round(remaining / hourly_local, 1)
        if hourly_local > 0 and remaining > 0
        else None
    )
    used_pct = round(min(100.0, (total_spent / total) * 100.0), 1) if total > 0 else 0.0

    return {
        "currency": code,
        "symbol": symbol,
        "decimals": decimals,
        "fx_per_usd": fx_rate,
        "total": total,
        "total_usd": total,  # backwards-compatible alias
        "manual_spent_offset": manual_offset,
        "manual_spent_offset_usd": manual_offset,
        "bq_synced_spent": _fmt(bq_synced),
        "tracked_spent": _fmt(tracked_spent),
        "total_spent": total_spent,
        "total_spent_usd": total_spent,
        "remaining": remaining,
        "remaining_usd": remaining,
        "used_percent": used_pct,
        "expiry_date": expiry_str or None,
        "days_until_expiry": days_left,
        "expired": expired,
        "daily_budget": daily_budget,
        "daily_budget_usd": daily_budget,
        "hourly_rate_local": hourly_local,
        "hourly_rate_usd": round(live_hourly_rate_usd, 4),
        "estimated_hours_remaining": est_hours_left,
        "bigquery_export_table": bq_table,
        "bq_resolved_table": str(acct.get("bq_resolved_table") or ""),
        "bq_last_synced_at": acct.get("bq_last_synced_at"),
        "bq_latest_usage_time": acct.get("bq_latest_usage_time"),
        "bq_last_error": str(acct.get("bq_last_error") or ""),
        "has_bq_sync": has_bq_sync,
    }
