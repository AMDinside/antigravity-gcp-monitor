"""GCE machine catalog & hourly cost estimator (Spot + On-Demand + Boot Disk)."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any, Optional

from settings import PLUGIN_ROOT

CATALOG_PATH = PLUGIN_ROOT / "assets" / "machine_catalog.json"

CURRENCIES: dict[str, dict[str, Any]] = {
    "USD": {"code": "USD", "symbol": "$", "name": "美元 (USD)", "decimals": 2, "fx_per_usd": 1.0, "default_credit": 300.0, "default_low_threshold": 30.0},
    "JPY": {"code": "JPY", "symbol": "¥", "name": "日元 (JPY)", "decimals": 0, "fx_per_usd": 150.0, "default_credit": 45000.0, "default_low_threshold": 4500.0},
    "EUR": {"code": "EUR", "symbol": "€", "name": "欧元 (EUR)", "decimals": 2, "fx_per_usd": 0.92, "default_credit": 280.0, "default_low_threshold": 28.0},
    "GBP": {"code": "GBP", "symbol": "£", "name": "英镑 (GBP)", "decimals": 2, "fx_per_usd": 0.79, "default_credit": 240.0, "default_low_threshold": 24.0},
    "TWD": {"code": "TWD", "symbol": "NT$", "name": "新台币 (TWD)", "decimals": 0, "fx_per_usd": 32.0, "default_credit": 9600.0, "default_low_threshold": 960.0},
    "HKD": {"code": "HKD", "symbol": "HK$", "name": "港币 (HKD)", "decimals": 2, "fx_per_usd": 7.8, "default_credit": 2340.0, "default_low_threshold": 234.0},
    "SGD": {"code": "SGD", "symbol": "S$", "name": "新加坡元 (SGD)", "decimals": 2, "fx_per_usd": 1.34, "default_credit": 400.0, "default_low_threshold": 40.0},
    "KRW": {"code": "KRW", "symbol": "₩", "name": "韩元 (KRW)", "decimals": 0, "fx_per_usd": 1380.0, "default_credit": 414000.0, "default_low_threshold": 41400.0},
    "CNY": {"code": "CNY", "symbol": "¥", "name": "人民币 (CNY)", "decimals": 2, "fx_per_usd": 7.2, "default_credit": 2160.0, "default_low_threshold": 216.0},
}


def get_currency_meta(currency: str = "USD", custom_fx_per_usd: Optional[float] = None) -> dict[str, Any]:
    code = (currency or "USD").strip().upper()
    meta = dict(CURRENCIES.get(code, CURRENCIES["USD"]))
    if custom_fx_per_usd is not None and float(custom_fx_per_usd) > 0:
        meta["fx_per_usd"] = float(custom_fx_per_usd)
    return meta


def convert_usd(amount_usd: float, currency: str = "USD", custom_fx_per_usd: Optional[float] = None) -> float:
    meta = get_currency_meta(currency, custom_fx_per_usd)
    val = float(amount_usd) * float(meta["fx_per_usd"])
    decimals = int(meta["decimals"])
    return round(val, max(2, decimals) if abs(val) < 1 and decimals == 0 else decimals)

# Fallback per-vCPU / per-GB-RAM On-Demand USD/hr approximations for arbitrary custom machine types
_FAMILY_RATES = {
    "e2": (0.021811, 0.002923),
    "n2": (0.031611, 0.004237),
    "n2d": (0.027495, 0.003685),
    "c2": (0.033980, 0.004555),
    "c3": (0.033770, 0.004528),
    "n1": (0.031611, 0.004237),
    "g2": (0.031611, 0.004237),
    "a2": (0.031611, 0.004237),
}

_GPU_HOURLY_USD = {
    "nvidia-tesla-t4": 0.35,
    "nvidia-l4": 0.56,
    "nvidia-tesla-v100": 2.48,
    "nvidia-tesla-p100": 1.46,
    "nvidia-tesla-a100": 2.93,
    "nvidia-a100-80gb": 3.93,
    "nvidia-h100-80gb": 10.50,
}

_GPU_VRAM_GB = {
    "nvidia-tesla-t4": 16,
    "nvidia-l4": 24,
    "nvidia-tesla-v100": 16,
    "nvidia-tesla-p100": 16,
    "nvidia-tesla-a100": 40,
    "nvidia-a100-80gb": 80,
    "nvidia-h100-80gb": 80,
}

_GPU_SHORT = {
    "nvidia-tesla-t4": "T4",
    "nvidia-l4": "L4",
    "nvidia-tesla-v100": "V100",
    "nvidia-tesla-p100": "P100",
    "nvidia-tesla-a100": "A100-40G",
    "nvidia-a100-80gb": "A100-80G",
    "nvidia-h100-80gb": "H100-80G",
}


@lru_cache(maxsize=1)
def load_machine_catalog() -> dict[str, Any]:
    if not CATALOG_PATH.exists():
        return {"presets": [], "default_zones": ["us-central1-a"], "spot_discount_default": 0.70}
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def list_presets() -> list[dict[str, Any]]:
    return list(load_machine_catalog().get("presets") or [])


def resolve_preset(preset_id: str) -> Optional[dict[str, Any]]:
    key = (preset_id or "").strip().lower()
    for p in list_presets():
        if p["id"].lower() == key or p["machine_type"].lower() == key:
            return dict(p)
    return None


def short_gpu_name(accel_type: str) -> str:
    clean = (accel_type or "").split("/")[-1].lower()
    return _GPU_SHORT.get(clean, clean.upper() if clean else "")


def estimate_disk_hourly_usd(disk_gb: int = 50, disk_type: str = "pd-balanced") -> float:
    catalog = load_machine_catalog()
    rates = catalog.get("disk_gb_hourly") or {}
    clean_type = (disk_type or "pd-balanced").split("/")[-1]
    per_gb = float(rates.get(clean_type, 0.000137))
    return round(max(0, disk_gb) * per_gb, 4)


def parse_machine_type_fallback(machine_type: str) -> tuple[int, float]:
    clean = (machine_type or "").split("/")[-1].lower()
    m = re.match(r"^[a-z0-9]+-(?:standard|highmem|highcpu|ultramem|megamem|highgpu|megagpu)-(\d+)", clean)
    if m:
        vcpus = int(m.group(1))
        if "highmem" in clean:
            mem = vcpus * 8.0
        elif "highcpu" in clean:
            mem = vcpus * 1.0
        else:
            mem = vcpus * 4.0
        return vcpus, mem
    return 4, 16.0


def estimate_instance_hourly_usd(
    machine_type: str,
    accelerator_type: str = "",
    accelerator_count: int = 0,
    spot: bool = False,
    disk_gb: int = 50,
    disk_type: str = "pd-balanced",
    status: str = "RUNNING",
) -> dict[str, float]:
    """Return hourly compute, disk, and total USD estimates for a GCE VM."""
    disk_hr = estimate_disk_hourly_usd(disk_gb, disk_type)
    if status.upper() in ("TERMINATED", "STOPPED", "STOPPING", "SUSPENDED"):
        return {
            "compute_hourly_usd": 0.0,
            "disk_hourly_usd": disk_hr,
            "total_hourly_usd": disk_hr,
        }

    clean_mt = (machine_type or "").split("/")[-1].lower()
    clean_acc = (accelerator_type or "").split("/")[-1].lower()

    matched = None
    for p in list_presets():
        if p["machine_type"].lower() == clean_mt and (p.get("accelerator_type") or "").lower() == clean_acc:
            if int(p.get("accelerator_count") or 0) == int(accelerator_count or 0):
                matched = p
                break

    if matched is not None:
        compute_hr = float(matched["hourly_spot_usd"] if spot else matched["hourly_ondemand_usd"])
    else:
        family = clean_mt.split("-")[0] if "-" in clean_mt else "n2"
        vcpu_rate, mem_rate = _FAMILY_RATES.get(family, (0.031611, 0.004237))
        vcpus, mem_gb = parse_machine_type_fallback(clean_mt)
        base_compute = vcpus * vcpu_rate + mem_gb * mem_rate
        gpu_rate = _GPU_HOURLY_USD.get(clean_acc, 0.60) * max(0, int(accelerator_count or 0))
        ondemand = base_compute + gpu_rate
        discount = float(load_machine_catalog().get("spot_discount_default", 0.70))
        compute_hr = ondemand * (1.0 - discount) if spot else ondemand

    compute_hr = round(compute_hr, 4)
    return {
        "compute_hourly_usd": compute_hr,
        "disk_hourly_usd": disk_hr,
        "total_hourly_usd": round(compute_hr + disk_hr, 4),
    }


def normalize_machine_spec(
    machine_type: str,
    accelerator_type: str = "",
    accelerator_count: int = 0,
    disk_type: str = "pd-balanced",
) -> tuple[str, str, int, str, list[str]]:
    """Clamp invalid GCE machine/accelerator/disk combinations before calling instances.insert.

    Prevents HTTP 400 errors (matching Colab Monitor v0.8.0's single-shape clamping):
    - `c3-*` requires `pd-ssd` or `hyperdisk-balanced` (never `pd-balanced`).
    - `g2-*` and `a2-*` are pre-bundled accelerator families; drop incompatible extra attachments.
    Returns (machine_type, accelerator_type, accelerator_count, disk_type, warnings).
    """
    mt = (machine_type or "n2-standard-8").strip()
    acc_type = (accelerator_type or "").strip()
    acc_cnt = max(0, int(accelerator_count or 0))
    dt = (disk_type or "pd-balanced").strip()
    warnings: list[str] = []

    family = mt.lower().split("-", 1)[0]
    if family == "c3" and dt not in ("pd-ssd", "hyperdisk-balanced"):
        warnings.append(f"机型 {mt} 不支持 {dt} 系统盘，已自动切换为 pd-ssd")
        dt = "pd-ssd"

    # Pre-bundled GPU families: g2-* includes L4, a2-* includes A100
    if family == "g2":
        if acc_type and acc_type.lower() != "nvidia-l4":
            warnings.append(f"机型 {mt} 为 L4 专属家族，已忽略不兼容加速器 {acc_type}")
            acc_type = "nvidia-l4"
        if acc_cnt <= 0:
            acc_type = "nvidia-l4"
            acc_cnt = 2 if mt.lower().endswith("-24") else 1
    elif family == "a2":
        if acc_type and "a100" not in acc_type.lower():
            warnings.append(f"机型 {mt} 为 A100 专属家族，已忽略不兼容加速器 {acc_type}")
            acc_type = "nvidia-tesla-a100"
        if acc_cnt <= 0:
            acc_type = "nvidia-tesla-a100"
            acc_cnt = 1

    return mt, acc_type, acc_cnt, dt, warnings


def evaluate_preset_quota(
    preset: dict[str, Any], quotas_info: dict[str, Any]
) -> dict[str, Any]:
    """Attach quota availability metadata (`quota_ok`, `spot_quota_ok`, `quota_reason`) to a preset."""
    quotas = (quotas_info or {}).get("quotas") or {}
    if not quotas:
        return {"quota_ok": True, "spot_quota_ok": True, "quota_reason": ""}

    vcpus = int(preset.get("vcpus") or 0)
    acc_cnt = int(preset.get("accelerator_count") or 0)
    family_metric = str(preset.get("quota_metric") or "")
    reasons: list[str] = []

    if acc_cnt > 0:
        g_lim = quotas.get("GPUS_ALL_REGIONS", {}).get("limit")
        if g_lim is not None and g_lim < acc_cnt:
            reasons.append(f"GPUS_ALL_REGIONS={int(g_lim)}<{acc_cnt}")
        if family_metric and family_metric in quotas:
            f_lim = quotas[family_metric].get("limit", 0)
            f_use = quotas[family_metric].get("usage", 0)
            if (f_lim - f_use) < acc_cnt:
                reasons.append(f"{family_metric} 可用={int(f_lim - f_use)}<{acc_cnt}")
    else:
        cpu_total = quotas.get("CPUS")
        if cpu_total and (cpu_total["limit"] - cpu_total["usage"]) < vcpus:
            reasons.append(f"CPUS 可用={int(cpu_total['limit'] - cpu_total['usage'])}<{vcpus}")
        if family_metric and family_metric in quotas:
            fq = quotas[family_metric]
            if (fq["limit"] - fq["usage"]) < vcpus:
                reasons.append(f"{family_metric} 可用={int(fq['limit'] - fq['usage'])}<{vcpus}")

    preempt = quotas.get("PREEMPTIBLE_CPUS")
    spot_ok = True
    if preempt is not None and (preempt["limit"] - preempt["usage"]) < vcpus:
        spot_ok = False

    return {
        "quota_ok": len(reasons) == 0,
        "spot_quota_ok": spot_ok,
        "quota_reason": "，".join(reasons),
    }
