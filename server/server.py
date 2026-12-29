"""GCP Compute Monitor MCP Server — standalone GCE controller, SSH/SFTP runner & MCP App."""

from __future__ import annotations

import argparse
import asyncio
import base64
import logging
import os
import shlex
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from mcp import types
from mcp.server.mcpserver import Context, MCPServer

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from auth_manager import (  # noqa: E402
    begin_oauth_flow,
    complete_oauth_flow,
    enable_compute_api,
    enable_project_api,
    get_project_billing_and_api_status,
    import_adc_credentials,
    list_accessible_projects,
    load_credentials_for_account,
    rename_account,
    save_service_account_json,
    sign_out,
    switch_account,
)
from bigquery_sync import fetch_promotion_credits_from_bigquery  # noqa: E402
from console_jobs import ConsoleJob, ConsoleJobManager  # noqa: E402
from credits import (  # noqa: E402
    apply_bigquery_sync,
    compute_credit_summary,
    meter_active_burn,
    record_bigquery_error,
)
from gce_manager import (  # noqa: E402
    DEFAULT_SSH_USER,
    build_gcp_console_url,
    create_instance,
    delete_instance,
    ensure_instance_ssh_key,
    get_instance,
    get_project_and_region_quotas,
    list_instances,
    start_instance,
    stop_instance,
)
from gcs_mount import (  # noqa: E402
    DEFAULT_GCS_MOUNT_PATH,
    list_gcs_buckets,
    mount_gcs_on_vm,
    unmount_gcs_on_vm,
)
from pricing import (  # noqa: E402
    CURRENCIES,
    convert_usd,
    evaluate_preset_quota,
    get_currency_meta,
    list_presets,
    load_machine_catalog,
    resolve_preset,
)
from settings import (  # noqa: E402
    ALLOWED_POLL_INTERVALS,
    DEFAULT_PRESET,
    DEFAULT_ZONE,
    PLUGIN_ROOT,
    append_console_history,
    clear_console_history,
    collect_preferences,
    get_account_settings,
    get_active_account_id,
    get_console_history,
    get_data_dir,
    list_registered_accounts,
    load_settings,
    set_data_dir,
    update_settings,
)
from ssh_executor import (  # noqa: E402
    MAX_UI_UPLOAD_BYTES,
    delete_remote_file,
    download_from_vm,
    list_remote_files,
    probe_instance_specs,
    run_ssh_command,
    upload_to_vm,
    wait_for_ssh,
)

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [gcp-monitor] %(levelname)s %(message)s",
)
logger = logging.getLogger("gcp-monitor")

DEFAULT_HTML_PATH = PLUGIN_ROOT / "ui" / "dist" / "dashboard.html"
APP_URI = "ui://gcp-monitor/dashboard.html"

mcp = MCPServer("gcp-monitor")

PANE_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "GCP Compute"},
            {"type": "global", "title": "GCP Compute"},
        ]
    },
}
APP_ONLY_META = {"ui": {"visibility": ["app"]}}
MODEL_AND_APP_META = {"ui": {"visibility": ["model", "app"]}}

_specs_lock = threading.Lock()
_idle_tracker_lock = threading.Lock()
_last_active_ts: dict[str, float] = {}


def _mark_instance_active(key: str) -> None:
    if not key:
        return
    with _idle_tracker_lock:
        _last_active_ts[key] = time.monotonic()


def _get_idle_minutes(inst: dict[str, Any]) -> Optional[int]:
    if inst.get("status") != "RUNNING":
        return None
    key = f"{inst.get('zone')}/{inst.get('name')}"
    with _idle_tracker_lock:
        ts = _last_active_ts.get(key)
    if ts is not None:
        return max(0, int((time.monotonic() - ts) / 60))
    start_iso = inst.get("last_start_timestamp") or inst.get("creation_timestamp")
    if start_iso:
        try:
            dt = datetime.fromisoformat(str(start_iso).replace("Z", "+00:00"))
            return max(0, int((datetime.now(timezone.utc) - dt).total_seconds() / 60))
        except Exception:
            pass
    return None


def _cache_specs(account_id: Optional[str], zone: str, name: str, specs: dict[str, Any]) -> None:
    if not account_id:
        return
    key = f"{account_id}:{zone}/{name}"
    def _mutate(s: dict[str, Any]) -> dict[str, Any]:
        sc = s.setdefault("specs_cache", {})
        sc[key] = {**specs, "probed_at": datetime.now(timezone.utc).isoformat()}
        return s
    update_settings(_mutate)


def _get_cached_specs(account_id: Optional[str], zone: str, name: str) -> Optional[dict[str, Any]]:
    if not account_id:
        return None
    s = load_settings()
    return (s.get("specs_cache") or {}).get(f"{account_id}:{zone}/{name}")


def _record_history(command: str, res: dict[str, Any], instance: str, zone: str, account: str) -> None:
    _mark_instance_active(f"{zone}/{instance}")
    preview_bits = [
        str(res.get("stdout") or "").strip(),
        str(res.get("stderr") or "").strip(),
    ]
    preview = " | ".join(b for b in preview_bits if b)[:300]
    append_console_history(
        {
            "id": uuid.uuid4().hex[:10],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "command": command,
            "instance": instance,
            "zone": zone,
            "ok": bool(res.get("ok")),
            "exit_code": res.get("exit_code"),
            "elapsed_seconds": res.get("elapsed_seconds"),
            "output_preview": preview,
            "account": account,
        }
    )


def _on_job_finished(job: ConsoleJob) -> None:
    snap = job.snapshot()
    _record_history(
        command=job.command,
        res={
            "ok": snap["status"] == "done",
            "exit_code": snap.get("exit_code"),
            "stdout": snap.get("stdout"),
            "stderr": snap.get("stderr") or snap.get("error") or "",
            "elapsed_seconds": snap.get("elapsed_seconds"),
        },
        instance=job.instance,
        zone=job.zone,
        account=job.account,
    )


job_manager = ConsoleJobManager(on_finished=_on_job_finished)


def _require_project_id(creds: Any, settings: dict[str, Any], account_id: str) -> tuple[str, list[dict[str, Any]]]:
    acct = get_account_settings(settings, account_id)
    projects = list_accessible_projects(creds)
    pid = str(acct.get("project_id") or "").strip()
    if not pid and projects:
        pid = projects[0]["project_id"]
        def _save_p(s: dict[str, Any]) -> dict[str, Any]:
            b = s.get("accounts", {}).get(account_id)
            if isinstance(b, dict):
                b["project_id"] = pid
            return s
        update_settings(_save_p)
    return pid, projects


def _sync_bq_if_due(
    creds: Any, project_id: str, account_id: str, force: bool = False
) -> Optional[dict[str, Any]]:
    s = load_settings()
    acct = get_account_settings(s, account_id)
    export_ref = str(acct.get("bigquery_export_table") or "").strip()
    if not export_ref:
        return None
    if not force and acct.get("bq_last_synced_at"):
        try:
            last_dt = datetime.fromisoformat(str(acct["bq_last_synced_at"]).replace("Z", "+00:00"))
            if (datetime.now(timezone.utc) - last_dt).total_seconds() < 900:
                return None
        except Exception:
            pass
    try:
        res = fetch_promotion_credits_from_bigquery(creds, export_ref, query_project_id=project_id)
        apply_bigquery_sync(account_id, res)
        return res
    except Exception as exc:
        logger.warning("BigQuery credit sync failed: %s", exc)
        record_bigquery_error(account_id, str(exc))
        if force:
            raise
        return None


def _set_gcs_mount(account_id: str, zone: str, name: str, mount_info: Optional[dict[str, Any]]) -> None:
    key = f"{account_id}:{zone}/{name}"
    def _mutate(s: dict[str, Any]) -> dict[str, Any]:
        mounts = s.setdefault("gcs_mounts", {})
        if mount_info is None:
            mounts.pop(key, None)
        else:
            mounts[key] = {**mount_info, "mounted_at": datetime.now(timezone.utc).isoformat()}
        return s
    update_settings(_mutate)


def _get_gcs_mount(account_id: Optional[str], zone: str, name: str) -> Optional[dict[str, Any]]:
    if not account_id:
        return None
    s = load_settings()
    return (s.get("gcs_mounts") or {}).get(f"{account_id}:{zone}/{name}")


def _collect_snapshot(account: str = "", check_quotas: bool = True) -> dict[str, Any]:
    settings = load_settings()
    prefs = collect_preferences(settings)
    catalog = load_machine_catalog()
    creds, auth_err, aid = load_credentials_for_account(account=account)
    settings = load_settings()
    acct = get_account_settings(settings, aid)
    registered = list_registered_accounts(settings)
    active_id = get_active_account_id(settings) or aid

    if creds is None or not aid:
        credits_info = compute_credit_summary(settings, aid, live_hourly_rate=0.0)
        return {
            "authenticated": False,
            "account_id": aid,
            "email": acct.get("email"),
            "auth_type": acct.get("auth_type"),
            "error": auth_err or "未登录 Google Cloud",
            "project_id": acct.get("project_id") or "",
            "zone": acct.get("zone") or prefs["default_zone"],
            "projects": [],
            "api_status": {},
            "quotas": {},
            "instances": [],
            "credits": credits_info,
            "currencies": list(CURRENCIES.values()),
            "presets": catalog.get("presets") or [],
            "default_zones": catalog.get("default_zones") or [DEFAULT_ZONE],
            "preferences": prefs,
            "accounts": {"active_id": active_id, "items": registered},
            "history": get_console_history(prefs["console_history_limit"]),
            "alerts": [],
        }

    project_id, projects = _require_project_id(creds, settings, aid)
    zone = str(acct.get("zone") or prefs["default_zone"] or DEFAULT_ZONE)

    api_status: dict[str, Any] = {}
    quotas_info: dict[str, Any] = {}
    instances: list[dict[str, Any]] = []
    errors: list[str] = []

    if project_id:
        api_status = get_project_billing_and_api_status(creds, project_id, account_id=aid)
        if api_status.get("compute_api_enabled") is False:
            errors.append("当前项目尚未启用 Compute Engine API（compute.googleapis.com），请在面板点击一键启用。")
        else:
            try:
                instances = list_instances(creds, project_id, account_id=aid)
                for inst in instances:
                    inst["specs"] = _get_cached_specs(aid, inst["zone"], inst["name"])
                    inst["idle_minutes"] = _get_idle_minutes(inst)
                    if inst["status"] == "RUNNING":
                        inst["gcs_mount"] = _get_gcs_mount(aid, inst["zone"], inst["name"])
                    else:
                        inst["gcs_mount"] = None
            except Exception as exc:
                errors.append(str(exc))

            if check_quotas:
                try:
                    quotas_info = get_project_and_region_quotas(creds, project_id, zone, account_id=aid)
                except Exception as exc:
                    logger.debug("Quota check failed: %s", exc)
    else:
        errors.append("未检测到可用的 GCP Project ID，请在设置或项目栏手动输入。")

    running_count = sum(1 for i in instances if i["status"] == "RUNNING")
    total_hourly_rate = round(sum(float(i.get("total_hourly_usd") or 0.0) for i in instances), 4)
    compute_hourly_rate = round(sum(float(i.get("compute_hourly_usd") or 0.0) for i in instances), 4)

    _sync_bq_if_due(creds, project_id, aid, force=False)
    settings, _ = meter_active_burn(aid, total_hourly_rate)
    acct = get_account_settings(settings, aid)
    curr_code = str(acct.get("currency") or "USD").upper()
    custom_fx = float(acct.get("fx_rate_per_usd") or 0.0) or None
    curr_meta = get_currency_meta(curr_code, custom_fx)
    sym = str(curr_meta["symbol"])
    decs = int(curr_meta["decimals"])

    for inst in instances:
        inst["compute_hourly_local"] = convert_usd(float(inst.get("compute_hourly_usd") or 0.0), curr_code, custom_fx)
        inst["disk_hourly_local"] = convert_usd(float(inst.get("disk_hourly_usd") or 0.0), curr_code, custom_fx)
        inst["total_hourly_local"] = convert_usd(float(inst.get("total_hourly_usd") or 0.0), curr_code, custom_fx)

    presets_local = []
    for p in catalog.get("presets") or []:
        q_status = evaluate_preset_quota(p, quotas_info)
        presets_local.append({
            **p,
            **q_status,
            "hourly_ondemand_local": convert_usd(float(p["hourly_ondemand_usd"]), curr_code, custom_fx),
            "hourly_spot_local": convert_usd(float(p["hourly_spot_usd"]), curr_code, custom_fx),
        })

    credits_info = compute_credit_summary(settings, aid, live_hourly_rate_usd=total_hourly_rate)
    credits_info["running_count"] = running_count
    credits_info["compute_hourly_usd"] = compute_hourly_rate
    credits_info["compute_hourly_local"] = convert_usd(compute_hourly_rate, curr_code, custom_fx)

    alerts: list[dict[str, str]] = []
    idle_limit = prefs["idle_alert_minutes"]
    if idle_limit > 0:
        for inst in instances:
            idle_m = inst.get("idle_minutes")
            if inst["status"] == "RUNNING" and idle_m is not None and idle_m >= idle_limit:
                alerts.append(
                    {
                        "level": "warning",
                        "code": "idle_vm",
                        "message": f"实例 {inst['name']} ({inst['zone']}) 已运行/空闲 {idle_m} 分钟（约 {sym}{inst['total_hourly_local']:.{decs}f}/hr），不用时请及时停机或删除！",
                    }
                )
    if credits_info["remaining"] <= prefs["low_credit_threshold_usd"]:
        alerts.append(
            {
                "level": "warning",
                "code": "low_credit",
                "message": f"迎新赠金预计剩余 {sym}{credits_info['remaining']:,.{decs}f}（低于预警阈值 {sym}{prefs['low_credit_threshold_usd']:,.{decs}f}）。",
            }
        )
    if credits_info.get("bq_last_error"):
        alerts.append(
            {
                "level": "warning",
                "code": "bq_sync_error",
                "message": f"BigQuery 账单同步失败：{credits_info['bq_last_error']}",
            }
        )
    if quotas_info and quotas_info.get("gpu_quota_available") is False:
        alerts.append(
            {
                "level": "info",
                "code": "no_gpu_quota",
                "message": "当前项目 GPUS_ALL_REGIONS 配额为 0（未升级免费试用默认状态），可直接选用多核 CPU 算力跑渲染/仿真，或在配额页申请 GPU 提额。",
            }
        )
    if quotas_info and quotas_info.get("spot_cpu_quota_available") is False:
        alerts.append(
            {
                "level": "info",
                "code": "no_spot_quota",
                "message": f"当前区域 {quotas_info.get('region')} 的 PREEMPTIBLE_CPUS（Spot 抢占式）配额为 0，新建实例时请取消勾选 Spot（使用按需实例同样优先消耗迎新赠金）。",
            }
        )

    return {
        "authenticated": True,
        "account_id": aid,
        "email": acct.get("email") or aid,
        "account_label": acct.get("label") or "",
        "auth_type": acct.get("auth_type") or "",
        "error": " | ".join(errors) if errors else None,
        "project_id": project_id,
        "zone": zone,
        "projects": projects,
        "api_status": api_status,
        "quotas": quotas_info,
        "instances": instances,
        "credits": credits_info,
        "currencies": list(CURRENCIES.values()),
        "presets": presets_local,
        "default_zones": catalog.get("default_zones") or [DEFAULT_ZONE],
        "preferences": prefs,
        "accounts": {
            "active_id": active_id,
            "items": [{**a, "active": a["id"] == active_id} for a in registered],
        },
        "history": get_console_history(prefs["console_history_limit"]),
        "alerts": alerts,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def _format_status_text(snap: dict[str, Any]) -> str:
    if not snap.get("authenticated"):
        return f"GCP Compute Monitor 未登录：{snap.get('error') or '请打开面板配置 Service Account JSON、OAuth2 或 ADC'}"
    c = snap.get("credits") or {}
    sym = str(c.get("symbol") or "$")
    decs = int(c.get("decimals") if c.get("decimals") is not None else 2)
    lines = [
        f"GCP 项目: {snap.get('project_id') or '(未选择)'} | 默认 Zone: {snap.get('zone')} | 货币: {c.get('currency', 'USD')} | 账号: {snap.get('email')}",
        (
            f"迎新赠金: 预计剩余 {sym}{c.get('remaining', 0):,.{decs}f} / {sym}{c.get('total', 300):,.{decs}f}"
            + (f"（距到期 {c['days_until_expiry']} 天，建议日均可用 {sym}{c.get('daily_budget') or 0:,.{decs}f}/天）" if c.get("days_until_expiry") is not None else "")
        ),
        f"当前计费速率: {sym}{c.get('hourly_rate_local', 0):,.{decs}f}/hr (${c.get('hourly_rate_usd', 0):.4f}/hr) | 运行中实例: {c.get('running_count', 0)}",
    ]
    quotas = snap.get("quotas") or {}
    if quotas:
        gpu_ok = "可用" if quotas.get("gpu_quota_available") else "0（需在配额页申请 GPUS_ALL_REGIONS 提额）"
        lines.append(f"GPU 全局配额: {gpu_ok}")
    insts = snap.get("instances") or []
    if insts:
        lines.append("实例列表:")
        for i in insts:
            lines.append(
                f"  - {i['name']} ({i['zone']}) [{i['status']}] {i['hardware_label']} "
                f"IP={i.get('nat_ip') or '-'} ~{sym}{i.get('total_hourly_local', i['total_hourly_usd']):,.{decs}f}/hr"
            )
    else:
        lines.append("实例列表: 当前无 GCE 虚拟机（可在执行任务时自动创建）")
    if snap.get("error"):
        lines.append(f"提示/错误: {snap['error']}")
    return "\n".join(lines)


def _resolve_or_provision_instance(
    creds: Any,
    project_id: str,
    account_id: str,
    zone: str = "",
    instance: str = "",
    preset: str = DEFAULT_PRESET,
    spot: Optional[bool] = None,
    auto_create: bool = True,
    startup_packages: Optional[list[str]] = None,
) -> tuple[dict[str, Any], bool]:
    """Return (instance_dict, newly_created_or_started)."""
    settings = load_settings()
    prefs = collect_preferences(settings)
    acct = get_account_settings(settings, account_id)
    target_zone = zone.strip() or str(acct.get("zone") or prefs["default_zone"] or DEFAULT_ZONE)
    use_spot = prefs["default_spot"] if spot is None else bool(spot)

    instances = list_instances(creds, project_id)
    if instance.strip():
        matches = [i for i in instances if i["name"] == instance.strip() and (not zone.strip() or i["zone"] == zone.strip())]
        if not matches:
            raise ValueError(f"在项目 {project_id} 中未找到实例 '{instance}'")
        target = matches[0]
        if target["status"] == "TERMINATED":
            target = start_instance(creds, project_id, target["zone"], target["name"])
            ensure_instance_ssh_key(creds, project_id, target["zone"], target["name"])
            wait_for_ssh(target["nat_ip"], timeout=90.0).close()
            return target, True
        if target["status"] != "RUNNING":
            raise RuntimeError(f"实例 {target['name']} 当前状态为 {target['status']}，暂不可执行任务")
        ensure_instance_ssh_key(creds, project_id, target["zone"], target["name"])
        return target, False

    running = [i for i in instances if i["status"] == "RUNNING"]
    if running:
        target = running[0]
        ensure_instance_ssh_key(creds, project_id, target["zone"], target["name"])
        return target, False

    if not auto_create:
        raise RuntimeError("当前没有运行中的 GCE 实例，且 auto_create=False。请先启动或创建实例。")

    created = create_instance(
        creds=creds,
        project_id=project_id,
        zone=target_zone,
        preset=preset or prefs["default_preset"] or DEFAULT_PRESET,
        spot=use_spot,
        max_run_minutes=prefs["default_max_run_minutes"],
        startup_packages=startup_packages,
    )
    wait_for_ssh(created["nat_ip"], timeout=120.0).close()
    try:
        specs = probe_instance_specs(created["nat_ip"])
        _cache_specs(account_id, created["zone"], created["name"], specs)
        created["specs"] = specs
    except Exception as exc:
        logger.debug("Initial specs probe skipped: %s", exc)
    return created, True


def _apply_auto_teardown(
    creds: Any,
    project_id: str,
    inst: dict[str, Any],
    auto_stop: bool,
    auto_delete: bool,
) -> Optional[dict[str, Any]]:
    if auto_delete:
        return delete_instance(creds, project_id, inst["zone"], inst["name"])
    if auto_stop:
        return stop_instance(creds, project_id, inst["zone"], inst["name"])
    return None


@mcp.resource(
    APP_URI,
    name="GCP Compute Monitor Dashboard",
    description="Interactive Google Cloud Compute Engine & Welcome-Credit workbench",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def dashboard_html() -> str:
    html_path = Path(os.environ.get("GCP_MONITOR_APP_HTML", str(DEFAULT_HTML_PATH)))
    if not html_path.is_file():
        return (
            "<!doctype html><html><body style='font-family:sans-serif;padding:24px'>"
            "<h3>GCP Compute Monitor UI 未构建</h3>"
            f"<p>找不到构建产物：{html_path}</p></body></html>"
        )
    return html_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Model + App Tools
# ---------------------------------------------------------------------------


@mcp.tool(
    name="open_gcp_monitor",
    title="GCP Compute Monitor",
    meta=PANE_META,
)
async def open_gcp_monitor(account: str = "") -> types.CallToolResult:
    """Open or refresh the interactive GCP Compute Monitor dashboard & SSH console."""
    snap = await asyncio.to_thread(_collect_snapshot, account, True)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=_format_status_text(snap))],
        structuredContent=snap,
    )


@mcp.tool(meta=MODEL_AND_APP_META)
async def get_gcp_status(account: str = "", check_quotas: bool = True) -> dict[str, Any]:
    """Query GCP welcome-credit balance, expiry countdown, hourly burn rate, project quotas, and GCE VMs."""
    snap = await asyncio.to_thread(_collect_snapshot, account, check_quotas)
    return {
        "summary": _format_status_text(snap),
        "authenticated": snap["authenticated"],
        "project_id": snap.get("project_id"),
        "zone": snap.get("zone"),
        "credits": snap.get("credits"),
        "quotas": snap.get("quotas"),
        "instances": snap.get("instances"),
        "alerts": snap.get("alerts"),
        "error": snap.get("error"),
    }


@mcp.tool(meta=MODEL_AND_APP_META)
async def set_credit_config(
    currency: Optional[str] = None,
    fx_rate_per_usd: Optional[float] = None,
    credit_total: Optional[float] = None,
    credit_total_usd: Optional[float] = None,
    expiry_date: Optional[str] = None,
    manual_spent_offset: Optional[float] = None,
    manual_spent_offset_usd: Optional[float] = None,
    bigquery_export_table: Optional[str] = None,
    default_zone: Optional[str] = None,
    default_preset: Optional[str] = None,
    default_spot: Optional[bool] = None,
    project_id: Optional[str] = None,
    account: str = "",
) -> dict[str, Any]:
    """Configure welcome-credit currency (e.g. JPY/USD), total amount, expiry date, BigQuery export table, spent offset, zone, and Spot default."""
    creds, err, aid = load_credentials_for_account(account=account)
    if not aid:
        raise RuntimeError(err or "尚未配置 Google Cloud 账号")

    def _mutate(s: dict[str, Any]) -> dict[str, Any]:
        bucket = s.setdefault("accounts", {}).setdefault(aid, {})
        prefs = s.setdefault("preferences", {})
        if currency is not None and currency.strip():
            code = currency.strip().upper()
            if code not in CURRENCIES:
                raise ValueError(f"不支持的货币代码: {code}")
            bucket["currency"] = code
        if fx_rate_per_usd is not None:
            bucket["fx_rate_per_usd"] = max(0.0, float(fx_rate_per_usd))
        total_val = credit_total if credit_total is not None else credit_total_usd
        if total_val is not None:
            bucket["credit_total"] = round(max(0.0, float(total_val)), 2)
            bucket["credit_total_usd"] = bucket["credit_total"]
        if expiry_date is not None:
            bucket["credit_expiry_date"] = expiry_date.strip()
        offset_val = manual_spent_offset if manual_spent_offset is not None else manual_spent_offset_usd
        if offset_val is not None:
            bucket["manual_spent_offset"] = round(max(0.0, float(offset_val)), 2)
            bucket["manual_spent_offset_usd"] = bucket["manual_spent_offset"]
        if bigquery_export_table is not None:
            bucket["bigquery_export_table"] = bigquery_export_table.strip()
            bucket["bq_last_error"] = ""
        if default_zone is not None and default_zone.strip():
            bucket["zone"] = default_zone.strip()
            prefs["default_zone"] = default_zone.strip()
        if project_id is not None and project_id.strip():
            bucket["project_id"] = project_id.strip()
        if default_preset is not None and default_preset.strip():
            prefs["default_preset"] = default_preset.strip()
        if default_spot is not None:
            prefs["default_spot"] = bool(default_spot)
        return s

    updated = update_settings(_mutate)
    summary = compute_credit_summary(updated, aid)
    return {"ok": True, "account_id": aid, "credits": summary}


@mcp.tool(meta=MODEL_AND_APP_META)
async def sync_gcp_credits_from_bigquery(
    bigquery_export_table: str = "", account: str = ""
) -> dict[str, Any]:
    """Query BigQuery Cloud Billing Export to sync real PROMOTION credit consumption and billing currency."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    settings = load_settings()
    project_id, _ = _require_project_id(creds, settings, aid)
    if bigquery_export_table.strip():
        def _save_tbl(s: dict[str, Any]) -> dict[str, Any]:
            s.setdefault("accounts", {}).setdefault(aid, {})["bigquery_export_table"] = bigquery_export_table.strip()
            return s
        update_settings(_save_tbl)
    sync_res = await asyncio.to_thread(_sync_bq_if_due, creds, project_id, aid, True)
    summary = compute_credit_summary(load_settings(), aid)
    return {"ok": True, "sync": sync_res, "credits": summary}


@mcp.tool(meta=MODEL_AND_APP_META)
async def create_gcp_instance(
    preset: str = "cpu-render-8",
    name: str = "",
    zone: str = "",
    machine_type: str = "",
    accelerator_type: str = "",
    accelerator_count: int = 0,
    spot: bool = True,
    disk_size_gb: int = 50,
    disk_type: str = "pd-balanced",
    max_run_minutes: int = 180,
    auto_delete_on_max_run: bool = False,
    startup_packages: Optional[list[str]] = None,
    startup_script: str = "",
    enable_gcs_scope: bool = False,
    account: str = "",
    ctx: Optional[Context] = None,
) -> dict[str, Any]:
    """Provision a Google Cloud Compute Engine VM (Spot/On-Demand, CPU or GPU), configure SSH, and probe specs."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    settings = load_settings()
    project_id, _ = _require_project_id(creds, settings, aid)
    if not project_id:
        raise RuntimeError("请先选择或设置 GCP Project ID")
    acct = get_account_settings(settings, aid)
    target_zone = zone.strip() or str(acct.get("zone") or DEFAULT_ZONE)

    if ctx:
        await ctx.report_progress(1, 3, f"正在申请 GCE 实例 ({preset}, zone={target_zone}, spot={spot})...")
    inst = await asyncio.to_thread(
        create_instance,
        creds=creds,
        project_id=project_id,
        zone=target_zone,
        preset=preset,
        name=name,
        machine_type=machine_type,
        accelerator_type=accelerator_type,
        accelerator_count=accelerator_count,
        spot=spot,
        disk_size_gb=disk_size_gb,
        disk_type=disk_type,
        max_run_minutes=max_run_minutes,
        auto_delete_on_max_run=auto_delete_on_max_run,
        startup_packages=startup_packages,
        startup_script=startup_script,
        enable_gcs_scope=enable_gcs_scope,
    )
    if ctx:
        await ctx.report_progress(2, 3, f"等待实例 {inst['name']} ({inst['nat_ip']}) SSH 就绪...")
    await asyncio.to_thread(lambda: wait_for_ssh(inst["nat_ip"], timeout=120.0).close())
    try:
        specs = await asyncio.to_thread(probe_instance_specs, inst["nat_ip"])
        _cache_specs(aid, inst["zone"], inst["name"], specs)
        inst["specs"] = specs
    except Exception as exc:
        logger.debug("Specs probe skipped: %s", exc)
    _mark_instance_active(f"{inst['zone']}/{inst['name']}")
    if ctx:
        await ctx.report_progress(3, 3, f"实例 {inst['name']} 已就绪")
    return {"ok": True, "project_id": project_id, "instance": inst}


@mcp.tool(meta=MODEL_AND_APP_META)
async def list_gcp_buckets(account: str = "") -> dict[str, Any]:
    """List Google Cloud Storage (GCS) buckets in the active project."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    buckets = await asyncio.to_thread(list_gcs_buckets, creds, project_id, aid)
    return {"ok": True, "project_id": project_id, "buckets": buckets}


@mcp.tool(meta=MODEL_AND_APP_META)
async def mount_gcp_storage(
    bucket: str,
    mount_path: str = DEFAULT_GCS_MOUNT_PATH,
    read_only: bool = False,
    instance: str = "",
    zone: str = "",
    account: str = "",
) -> dict[str, Any]:
    """Mount a Google Cloud Storage (GCS) bucket onto a running GCE VM via official gcsfuse."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    inst, _ = await asyncio.to_thread(
        _resolve_or_provision_instance, creds, project_id, aid, zone, instance, auto_create=False
    )
    res = await asyncio.to_thread(mount_gcs_on_vm, inst["nat_ip"], bucket, mount_path, read_only)
    _set_gcs_mount(aid, inst["zone"], inst["name"], {"bucket": res["bucket"], "mount_path": res["mount_path"], "read_only": read_only})
    _mark_instance_active(f"{inst['zone']}/{inst['name']}")
    return {**res, "instance": inst["name"], "zone": inst["zone"]}


@mcp.tool(meta=MODEL_AND_APP_META)
async def unmount_gcp_storage(
    mount_path: str = DEFAULT_GCS_MOUNT_PATH,
    instance: str = "",
    zone: str = "",
    account: str = "",
) -> dict[str, Any]:
    """Unmount a GCS gcsfuse mount point from a running GCE VM."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    inst, _ = await asyncio.to_thread(
        _resolve_or_provision_instance, creds, project_id, aid, zone, instance, auto_create=False
    )
    res = await asyncio.to_thread(unmount_gcs_on_vm, inst["nat_ip"], mount_path)
    _set_gcs_mount(aid, inst["zone"], inst["name"], None)
    return {**res, "instance": inst["name"], "zone": inst["zone"]}


@mcp.tool(meta=MODEL_AND_APP_META)
async def inspect_gcp_instance(
    instance: str = "", zone: str = "", account: str = ""
) -> dict[str, Any]:
    """Probe CPU, RAM, disk, NVIDIA GPU/VRAM, and installed rendering/simulation tools on a running GCE VM."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    inst, _ = await asyncio.to_thread(
        _resolve_or_provision_instance, creds, project_id, aid, zone, instance, auto_create=False
    )
    specs = await asyncio.to_thread(probe_instance_specs, inst["nat_ip"])
    _cache_specs(aid, inst["zone"], inst["name"], specs)
    _mark_instance_active(f"{inst['zone']}/{inst['name']}")
    return {"ok": True, "instance": inst["name"], "zone": inst["zone"], "nat_ip": inst["nat_ip"], "specs": specs}


@mcp.tool(meta=MODEL_AND_APP_META)
async def start_gcp_instance(instance: str, zone: str = "", account: str = "") -> dict[str, Any]:
    """Start a TERMINATED GCE instance and wait until SSH is ready."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    if not zone.strip():
        matches = [i for i in await asyncio.to_thread(list_instances, creds, project_id) if i["name"] == instance]
        if not matches:
            raise ValueError(f"未找到实例 {instance}")
        zone = matches[0]["zone"]
    inst = await asyncio.to_thread(start_instance, creds, project_id, zone, instance)
    await asyncio.to_thread(ensure_instance_ssh_key, creds, project_id, zone, instance)
    await asyncio.to_thread(lambda: wait_for_ssh(inst["nat_ip"], timeout=120.0).close())
    _mark_instance_active(f"{zone}/{instance}")
    return {"ok": True, "instance": inst}


@mcp.tool(meta=MODEL_AND_APP_META)
async def stop_gcp_instance(instance: str, zone: str = "", account: str = "") -> dict[str, Any]:
    """Stop a RUNNING GCE instance ($0.00/hr compute billing while preserving disk and installed tools)."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    if not zone.strip():
        matches = [i for i in await asyncio.to_thread(list_instances, creds, project_id) if i["name"] == instance]
        if not matches:
            raise ValueError(f"未找到实例 {instance}")
        zone = matches[0]["zone"]
    inst = await asyncio.to_thread(stop_instance, creds, project_id, zone, instance)
    snap = await asyncio.to_thread(_collect_snapshot, account, False)
    return {
        "ok": True,
        "instance": inst,
        "compute_hourly_usd": 0.0,
        "total_project_hourly_usd": snap["credits"]["hourly_rate_usd"],
        "remaining_credit_usd": snap["credits"]["remaining_usd"],
    }


@mcp.tool(meta=MODEL_AND_APP_META)
async def delete_gcp_instance(instance: str, zone: str = "", account: str = "") -> dict[str, Any]:
    """Permanently delete a GCE instance and its boot disk ($0.00/hr total)."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    if not zone.strip():
        matches = [i for i in await asyncio.to_thread(list_instances, creds, project_id) if i["name"] == instance]
        if not matches:
            raise ValueError(f"未找到实例 {instance}")
        zone = matches[0]["zone"]
    res = await asyncio.to_thread(delete_instance, creds, project_id, zone, instance)
    snap = await asyncio.to_thread(_collect_snapshot, account, False)
    return {
        "ok": True,
        "deleted": res,
        "total_project_hourly_usd": snap["credits"]["hourly_rate_usd"],
        "remaining_credit_usd": snap["credits"]["remaining_usd"],
    }


@mcp.tool(meta=MODEL_AND_APP_META)
async def run_gcp_shell(
    command: str,
    instance: str = "",
    zone: str = "",
    preset: str = "cpu-render-8",
    spot: Optional[bool] = None,
    auto_create: bool = True,
    auto_stop: bool = False,
    auto_delete: bool = False,
    timeout: int = 300,
    cwd: str = "",
    env: Optional[dict[str, str]] = None,
    account: str = "",
) -> dict[str, Any]:
    """Run a Bash command on a GCE VM over SSH (auto-provisions VM if needed, supports auto_stop/auto_delete)."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    inst, provisioned = await asyncio.to_thread(
        _resolve_or_provision_instance, creds, project_id, aid, zone, instance, preset, spot, auto_create
    )
    res = await asyncio.to_thread(
        run_ssh_command, inst["nat_ip"], command, DEFAULT_SSH_USER, cwd, env, float(timeout)
    )
    _record_history(command, res, inst["name"], inst["zone"], aid)
    teardown = await asyncio.to_thread(_apply_auto_teardown, creds, project_id, inst, auto_stop, auto_delete)
    return {
        **res,
        "instance": inst["name"],
        "zone": inst["zone"],
        "provisioned_now": provisioned,
        "teardown": teardown,
    }


@mcp.tool(meta=MODEL_AND_APP_META)
async def run_gcp_python(
    code: str = "",
    file_path: str = "",
    instance: str = "",
    zone: str = "",
    preset: str = "cpu-render-8",
    spot: Optional[bool] = None,
    auto_create: bool = True,
    auto_stop: bool = False,
    auto_delete: bool = False,
    timeout: int = 600,
    cwd: str = "~/workspace",
    env: Optional[dict[str, str]] = None,
    account: str = "",
) -> dict[str, Any]:
    """Execute inline Python code or a local .py script on a GCE VM over SSH."""
    if not code.strip() and not file_path.strip():
        raise ValueError("必须提供 code 或 file_path")
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    inst, provisioned = await asyncio.to_thread(
        _resolve_or_provision_instance, creds, project_id, aid, zone, instance, preset, spot, auto_create
    )

    if file_path.strip():
        src = Path(file_path).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"找不到本地 Python 文件: {src}")
        remote_script = f"/tmp/agy_run_{uuid.uuid4().hex[:8]}_{src.name}"
        await asyncio.to_thread(upload_to_vm, inst["nat_ip"], str(src), remote_script)
        cmd = f"python3 {shlex.quote(remote_script)}; rc=$?; rm -f {shlex.quote(remote_script)}; exit $rc"
        hist_label = f"python3 {src.name}"
    else:
        b64 = base64.b64encode(code.encode("utf-8")).decode("ascii")
        cmd = f"python3 -c \"import base64; exec(compile(base64.b64decode('{b64}').decode('utf-8'), '<gcp>', 'exec'))\""
        hist_label = code[:200]

    res = await asyncio.to_thread(
        run_ssh_command, inst["nat_ip"], cmd, DEFAULT_SSH_USER, cwd, env, float(timeout)
    )
    _record_history(hist_label, res, inst["name"], inst["zone"], aid)
    teardown = await asyncio.to_thread(_apply_auto_teardown, creds, project_id, inst, auto_stop, auto_delete)
    return {
        **res,
        "instance": inst["name"],
        "zone": inst["zone"],
        "provisioned_now": provisioned,
        "teardown": teardown,
    }


@mcp.tool(meta=MODEL_AND_APP_META)
async def run_gcp_workload(
    command: str,
    local_dir: str = "",
    remote_dir: str = "~/workspace",
    outputs_remote_path: str = "",
    outputs_local_dir: str = "",
    instance: str = "",
    zone: str = "",
    preset: str = "cpu-render-8",
    spot: Optional[bool] = None,
    auto_create: bool = True,
    auto_stop: bool = True,
    auto_delete: bool = False,
    setup_packages: Optional[list[str]] = None,
    timeout: int = 1800,
    env: Optional[dict[str, str]] = None,
    account: str = "",
    ctx: Optional[Context] = None,
) -> dict[str, Any]:
    """End-to-end rendering/simulation runner: provision VM -> upload project -> install tools -> run -> download outputs -> auto-stop/delete."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)

    if ctx:
        await ctx.report_progress(1, 5, "正在准备 Google Cloud 算力实例...")
    inst, provisioned = await asyncio.to_thread(
        _resolve_or_provision_instance,
        creds,
        project_id,
        aid,
        zone,
        instance,
        preset,
        spot,
        auto_create,
        setup_packages,
    )

    upload_res = None
    if local_dir.strip():
        if ctx:
            await ctx.report_progress(2, 5, f"正在上传项目目录到 {inst['name']}:{remote_dir}...")
        upload_res = await asyncio.to_thread(upload_to_vm, inst["nat_ip"], local_dir.strip(), remote_dir)

    if setup_packages and not provisioned:
        pkgs = " ".join(shlex.quote(p) for p in setup_packages if p.strip())
        if pkgs:
            await asyncio.to_thread(
                run_ssh_command,
                inst["nat_ip"],
                f"sudo DEBIAN_FRONTEND=noninteractive apt-get update -y && sudo apt-get install -y {pkgs}",
                DEFAULT_SSH_USER,
                remote_dir,
                None,
                300.0,
            )

    if ctx:
        await ctx.report_progress(3, 5, f"正在 {inst['name']} ({inst['hardware_label']}) 执行渲染/仿真任务...")
    exec_res = await asyncio.to_thread(
        run_ssh_command, inst["nat_ip"], command, DEFAULT_SSH_USER, remote_dir, env, float(timeout)
    )
    _record_history(command, exec_res, inst["name"], inst["zone"], aid)

    download_res = None
    if outputs_remote_path.strip() and outputs_local_dir.strip():
        if ctx:
            await ctx.report_progress(4, 5, f"正在回传输出产物 {outputs_remote_path}...")
        try:
            download_res = await asyncio.to_thread(
                download_from_vm, inst["nat_ip"], outputs_remote_path.strip(), outputs_local_dir.strip()
            )
        except Exception as exc:
            download_res = {"ok": False, "error": str(exc)}

    teardown = None
    # Only auto-delete if download didn't explicitly fail when outputs were requested
    safe_delete = auto_delete and (download_res is None or download_res.get("ok") is not False)
    if safe_delete or auto_stop:
        if ctx:
            await ctx.report_progress(5, 5, "正在自动关机释放算力计费...")
        teardown = await asyncio.to_thread(
            _apply_auto_teardown, creds, project_id, inst, auto_stop, safe_delete
        )

    return {
        **exec_res,
        "instance": inst["name"],
        "zone": inst["zone"],
        "hardware": inst["hardware_label"],
        "provisioned_now": provisioned,
        "upload": upload_res,
        "download": download_res,
        "teardown": teardown,
    }


@mcp.tool(meta=MODEL_AND_APP_META)
async def gcp_list_files(path: str = "~", instance: str = "", zone: str = "", account: str = "") -> dict[str, Any]:
    """List files and directories on a running GCE VM via SFTP."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    inst, _ = await asyncio.to_thread(
        _resolve_or_provision_instance, creds, project_id, aid, zone, instance, auto_create=False
    )
    res = await asyncio.to_thread(list_remote_files, inst["nat_ip"], path)
    return {"instance": inst["name"], "zone": inst["zone"], **res}


@mcp.tool(meta=MODEL_AND_APP_META)
async def gcp_upload_file(
    local_path: str,
    remote_path: str = "",
    instance: str = "",
    zone: str = "",
    preset: str = "cpu-render-8",
    spot: Optional[bool] = None,
    auto_create: bool = True,
    account: str = "",
) -> dict[str, Any]:
    """Upload a local file or folder (auto tar.gz) to a GCE VM via SFTP."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    inst, _ = await asyncio.to_thread(
        _resolve_or_provision_instance, creds, project_id, aid, zone, instance, preset, spot, auto_create
    )
    res = await asyncio.to_thread(upload_to_vm, inst["nat_ip"], local_path, remote_path)
    _mark_instance_active(f"{inst['zone']}/{inst['name']}")
    return {"instance": inst["name"], "zone": inst["zone"], **res}


@mcp.tool(meta=MODEL_AND_APP_META)
async def gcp_download_file(
    remote_path: str,
    local_path: str,
    instance: str = "",
    zone: str = "",
    account: str = "",
) -> dict[str, Any]:
    """Download a remote file or folder from a GCE VM to local disk via SFTP."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    inst, _ = await asyncio.to_thread(
        _resolve_or_provision_instance, creds, project_id, aid, zone, instance, auto_create=False
    )
    res = await asyncio.to_thread(download_from_vm, inst["nat_ip"], remote_path, local_path)
    _mark_instance_active(f"{inst['zone']}/{inst['name']}")
    return {"instance": inst["name"], "zone": inst["zone"], **res}


@mcp.tool(meta=MODEL_AND_APP_META)
async def gcp_delete_file(
    remote_path: str, instance: str = "", zone: str = "", account: str = ""
) -> dict[str, Any]:
    """Delete a remote file or directory on a GCE VM."""
    creds, err, aid = load_credentials_for_account(account=account)
    if creds is None or not aid:
        raise RuntimeError(err or "未登录 Google Cloud")
    project_id, _ = _require_project_id(creds, load_settings(), aid)
    inst, _ = await asyncio.to_thread(
        _resolve_or_provision_instance, creds, project_id, aid, zone, instance, auto_create=False
    )
    res = await asyncio.to_thread(delete_remote_file, inst["nat_ip"], remote_path)
    return {"instance": inst["name"], "zone": inst["zone"], **res}


@mcp.tool(meta=MODEL_AND_APP_META)
async def get_gcp_console_url(
    instance: str = "", zone: str = "", account: str = ""
) -> dict[str, str]:
    """Get Google Cloud Console URLs for instances, billing/credits, and quotas."""
    creds, err, aid = load_credentials_for_account(account=account)
    project_id = ""
    if creds and aid:
        project_id, _ = _require_project_id(creds, load_settings(), aid)
    return {
        "instances_url": build_gcp_console_url(project_id, zone, instance),
        "billing_url": f"https://console.cloud.google.com/billing?project={project_id}" if project_id else "https://console.cloud.google.com/billing",
        "quotas_url": f"https://console.cloud.google.com/iam-admin/quotas?project={project_id}" if project_id else "https://console.cloud.google.com/iam-admin/quotas",
    }


# ---------------------------------------------------------------------------
# App-Only UI Tools
# ---------------------------------------------------------------------------


def _app_err(exc: Exception) -> types.CallToolResult:
    logger.warning("App tool error: %s", exc)
    return types.CallToolResult(
        isError=True,
        content=[types.TextContent(type="text", text=str(exc) or exc.__class__.__name__)],
    )


@mcp.tool(meta=APP_ONLY_META)
async def app_refresh_status(account: str = "", check_quotas: bool = True) -> dict[str, Any]:
    return await asyncio.to_thread(_collect_snapshot, account, check_quotas)


@mcp.tool(meta=APP_ONLY_META)
async def app_save_service_account(json_text: str, label: str = "") -> Any:
    try:
        info = await asyncio.to_thread(save_service_account_json, json_text, label, True)
        snap = await asyncio.to_thread(_collect_snapshot, info["account_id"], True)
        return {"ok": True, "account": info, "snapshot": snap}
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_import_adc(label: str = "") -> Any:
    try:
        info = await asyncio.to_thread(import_adc_credentials, label)
        snap = await asyncio.to_thread(_collect_snapshot, info["account_id"], True)
        return {"ok": True, "account": info, "snapshot": snap}
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_begin_oauth(client_json: str, label: str = "") -> Any:
    try:
        url = await asyncio.to_thread(begin_oauth_flow, client_json, label)
        return {"ok": True, "auth_url": url}
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_complete_oauth(code_or_url: str) -> Any:
    try:
        info = await asyncio.to_thread(complete_oauth_flow, code_or_url)
        snap = await asyncio.to_thread(_collect_snapshot, info["account_id"], True)
        return {"ok": True, "account": info, "snapshot": snap}
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_switch_account(account_id: str) -> Any:
    try:
        aid = await asyncio.to_thread(switch_account, account_id)
        return await asyncio.to_thread(_collect_snapshot, aid, True)
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_rename_account(account_id: str, label: str) -> Any:
    try:
        await asyncio.to_thread(rename_account, account_id, label)
        return await asyncio.to_thread(_collect_snapshot, "", False)
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_sign_out(account_id: str = "") -> Any:
    try:
        await asyncio.to_thread(sign_out, account_id or None)
        return await asyncio.to_thread(_collect_snapshot, "", True)
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_select_project_zone(
    project_id: str = "", zone: str = "", enable_api: bool = False, enable_billing_api: bool = False
) -> Any:
    try:
        creds, err, aid = load_credentials_for_account()
        if creds is None or not aid:
            raise RuntimeError(err or "未登录")
        if project_id.strip() or zone.strip():
            def _mutate(s: dict[str, Any]) -> dict[str, Any]:
                b = s.setdefault("accounts", {}).setdefault(aid, {})
                if project_id.strip():
                    b["project_id"] = project_id.strip()
                if zone.strip():
                    b["zone"] = zone.strip()
                return s
            update_settings(_mutate)
        target_pid = project_id.strip() or str(get_account_settings(load_settings(), aid).get("project_id") or "")
        if enable_api and target_pid:
            await asyncio.to_thread(enable_compute_api, creds, target_pid)
        if enable_billing_api and target_pid:
            await asyncio.to_thread(enable_project_api, creds, target_pid, "cloudbilling.googleapis.com")
        return await asyncio.to_thread(_collect_snapshot, aid, True)
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_create_instance(
    preset: str = "cpu-render-8",
    name: str = "",
    zone: str = "",
    spot: bool = True,
    disk_size_gb: int = 50,
    max_run_minutes: int = 180,
    startup_packages: Optional[list[str]] = None,
    startup_script: str = "",
    enable_gcs_scope: bool = False,
) -> Any:
    try:
        res = await create_gcp_instance(
            preset=preset,
            name=name,
            zone=zone,
            spot=spot,
            disk_size_gb=disk_size_gb,
            max_run_minutes=max_run_minutes,
            startup_packages=startup_packages,
            startup_script=startup_script,
            enable_gcs_scope=enable_gcs_scope,
        )
        snap = await asyncio.to_thread(_collect_snapshot, "", True)
        return {"ok": True, "created": res["instance"], "snapshot": snap}
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_list_gcs_buckets() -> Any:
    try:
        return await list_gcp_buckets()
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_mount_gcs(
    bucket: str,
    mount_path: str = DEFAULT_GCS_MOUNT_PATH,
    read_only: bool = False,
    instance: str = "",
    zone: str = "",
) -> Any:
    try:
        res = await mount_gcp_storage(
            bucket=bucket, mount_path=mount_path, read_only=read_only, instance=instance, zone=zone
        )
        snap = await asyncio.to_thread(_collect_snapshot, "", False)
        return {"ok": True, "mount": res, "snapshot": snap}
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_unmount_gcs(
    mount_path: str = DEFAULT_GCS_MOUNT_PATH,
    instance: str = "",
    zone: str = "",
) -> Any:
    try:
        await unmount_gcp_storage(mount_path=mount_path, instance=instance, zone=zone)
        return await asyncio.to_thread(_collect_snapshot, "", False)
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_instance_action(action: str, instance: str, zone: str) -> Any:
    try:
        creds, err, aid = load_credentials_for_account()
        if creds is None or not aid:
            raise RuntimeError(err or "未登录")
        if action == "start":
            await start_gcp_instance(instance=instance, zone=zone)
        elif action == "stop":
            await stop_gcp_instance(instance=instance, zone=zone)
        elif action == "delete":
            await delete_gcp_instance(instance=instance, zone=zone)
        elif action == "probe":
            await inspect_gcp_instance(instance=instance, zone=zone)
        else:
            raise ValueError(f"未知操作: {action}")
        return await asyncio.to_thread(_collect_snapshot, aid, False)
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_start_console_job(
    command: str,
    instance: str = "",
    zone: str = "",
    preset: str = "cpu-render-8",
    spot: bool = True,
    cwd: str = "~/workspace",
) -> Any:
    try:
        creds, err, aid = load_credentials_for_account()
        if creds is None or not aid:
            raise RuntimeError(err or "未登录")
        project_id, _ = _require_project_id(creds, load_settings(), aid)
        inst, _ = await asyncio.to_thread(
            _resolve_or_provision_instance, creds, project_id, aid, zone, instance, preset, spot, True
        )

        def _runner(job: ConsoleJob) -> dict[str, Any]:
            return run_ssh_command(
                inst["nat_ip"],
                command,
                DEFAULT_SSH_USER,
                cwd=cwd,
                timeout=1800.0,
                on_output=job.append_output,
                cancel_event=job.cancel_event,
            )

        job = job_manager.start(command, inst["name"], inst["zone"], aid, _runner)
        return {"ok": True, "job": job.snapshot(), "instance": inst}
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_poll_console_job(job_id: str) -> Any:
    try:
        job = job_manager.get(job_id)
        if not job:
            raise ValueError(f"未找到控制台任务: {job_id}")
        return job.snapshot()
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_interrupt_console_job(job_id: str) -> dict[str, Any]:
    ok = job_manager.interrupt(job_id)
    return {"ok": ok}


@mcp.tool(meta=APP_ONLY_META)
async def app_list_remote_files(path: str = "~", instance: str = "", zone: str = "") -> Any:
    try:
        return await gcp_list_files(path=path, instance=instance, zone=zone)
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_upload_small_file(
    filename: str, content_base64: str, remote_dir: str = "~/workspace", instance: str = "", zone: str = ""
) -> Any:
    try:
        raw = base64.b64decode(content_base64)
        if len(raw) > MAX_UI_UPLOAD_BYTES:
            raise ValueError(f"面板直传限制为 {MAX_UI_UPLOAD_BYTES // (1024*1024)} MB")
        tmp = get_data_dir() / "tmp_uploads" / f"{uuid.uuid4().hex[:8]}_{Path(filename).name}"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(raw)
        try:
            rpath = f"{remote_dir.rstrip('/')}/{Path(filename).name}"
            return await gcp_upload_file(local_path=str(tmp), remote_path=rpath, instance=instance, zone=zone)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_upload_local_path(
    local_path: str, remote_path: str = "~/workspace", instance: str = "", zone: str = ""
) -> Any:
    try:
        return await gcp_upload_file(local_path=local_path, remote_path=remote_path, instance=instance, zone=zone)
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_download_to_downloads(
    remote_path: str, instance: str = "", zone: str = ""
) -> Any:
    try:
        dl_dir = Path.home() / "Downloads"
        return await gcp_download_file(remote_path=remote_path, local_path=str(dl_dir), instance=instance, zone=zone)
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_delete_remote_file(remote_path: str, instance: str = "", zone: str = "") -> Any:
    try:
        return await gcp_delete_file(remote_path=remote_path, instance=instance, zone=zone)
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_sync_bigquery() -> Any:
    try:
        creds, err, aid = load_credentials_for_account()
        if creds is None or not aid:
            raise RuntimeError(err or "未登录")
        settings = load_settings()
        project_id, _ = _require_project_id(creds, settings, aid)
        acct = get_account_settings(settings, aid)
        if not str(acct.get("bigquery_export_table") or "").strip():
            raise ValueError("请先在右上角 ⚙️ 设置中填写 BigQuery 账单导出表路径（如 project.dataset 或 project.dataset.gcp_billing_export_v1_...）")
        await asyncio.to_thread(_sync_bq_if_due, creds, project_id, aid, True)
        return await asyncio.to_thread(_collect_snapshot, aid, False)
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_save_settings(
    poll_interval_seconds: Optional[int] = None,
    default_zone: Optional[str] = None,
    default_preset: Optional[str] = None,
    default_spot: Optional[bool] = None,
    default_max_run_minutes: Optional[int] = None,
    idle_alert_minutes: Optional[int] = None,
    low_credit_threshold_usd: Optional[float] = None,
    console_history_limit: Optional[int] = None,
    currency: Optional[str] = None,
    fx_rate_per_usd: Optional[float] = None,
    credit_total: Optional[float] = None,
    credit_total_usd: Optional[float] = None,
    credit_expiry_date: Optional[str] = None,
    manual_spent_offset: Optional[float] = None,
    manual_spent_offset_usd: Optional[float] = None,
    bigquery_export_table: Optional[str] = None,
) -> Any:
    try:
        _, _, aid = load_credentials_for_account()

        def _mutate(s: dict[str, Any]) -> dict[str, Any]:
            p = s.setdefault("preferences", {})
            if poll_interval_seconds is not None and poll_interval_seconds in ALLOWED_POLL_INTERVALS:
                p["poll_interval_seconds"] = int(poll_interval_seconds)
            if default_zone is not None and default_zone.strip():
                p["default_zone"] = default_zone.strip()
            if default_preset is not None and default_preset.strip():
                p["default_preset"] = default_preset.strip()
            if default_spot is not None:
                p["default_spot"] = bool(default_spot)
            if default_max_run_minutes is not None:
                p["default_max_run_minutes"] = max(0, min(1440, int(default_max_run_minutes)))
            if idle_alert_minutes is not None:
                p["idle_alert_minutes"] = max(0, min(240, int(idle_alert_minutes)))
            if low_credit_threshold_usd is not None:
                p["low_credit_threshold_usd"] = max(0.0, float(low_credit_threshold_usd))
            if console_history_limit is not None:
                p["console_history_limit"] = max(1, min(50, int(console_history_limit)))
            if aid and aid in s.get("accounts", {}):
                b = s["accounts"][aid]
                if currency is not None and currency.strip().upper() in CURRENCIES:
                    b["currency"] = currency.strip().upper()
                if fx_rate_per_usd is not None:
                    b["fx_rate_per_usd"] = max(0.0, float(fx_rate_per_usd))
                tot = credit_total if credit_total is not None else credit_total_usd
                if tot is not None:
                    b["credit_total"] = round(max(0.0, float(tot)), 2)
                    b["credit_total_usd"] = b["credit_total"]
                if credit_expiry_date is not None:
                    b["credit_expiry_date"] = credit_expiry_date.strip()
                off = manual_spent_offset if manual_spent_offset is not None else manual_spent_offset_usd
                if off is not None:
                    b["manual_spent_offset"] = round(max(0.0, float(off)), 2)
                    b["manual_spent_offset_usd"] = b["manual_spent_offset"]
                if bigquery_export_table is not None:
                    b["bigquery_export_table"] = bigquery_export_table.strip()
                    b["bq_last_error"] = ""
                if default_zone is not None and default_zone.strip():
                    b["zone"] = default_zone.strip()
            return s

        update_settings(_mutate)
        return await asyncio.to_thread(_collect_snapshot, "", False)
    except Exception as exc:
        return _app_err(exc)


@mcp.tool(meta=APP_ONLY_META)
async def app_clear_history() -> Any:
    try:
        clear_console_history()
        return await asyncio.to_thread(_collect_snapshot, "", False)
    except Exception as exc:
        return _app_err(exc)


def main() -> None:
    parser = argparse.ArgumentParser(description="GCP Compute Monitor MCP Server")
    parser.add_argument("--data-dir", default="", help="Persistent plugin data directory")
    args, _ = parser.parse_known_args()
    if args.data_dir:
        set_data_dir(args.data_dir)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
