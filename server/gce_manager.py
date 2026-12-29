"""Direct Google Cloud Compute Engine (GCE) REST API v1 client."""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Optional

from google.auth.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession

from auth_manager import (
    ensure_ssh_keypair,
    format_network_error,
    get_authorized_session,
    request_with_retry,
)
from pricing import (
    estimate_instance_hourly_usd,
    normalize_machine_spec,
    resolve_preset,
    short_gpu_name,
)

logger = logging.getLogger("gcp-monitor.gce")

COMPUTE_BASE = "https://compute.googleapis.com/compute/v1"
DEFAULT_SSH_USER = "antigravity"
SSH_FIREWALL_NAME = "gcp-monitor-allow-ssh"
SSH_NETWORK_TAG = "gcp-monitor-ssh"


def zone_to_region(zone: str) -> str:
    parts = (zone or "us-central1-a").strip().split("-")
    if len(parts) >= 3:
        return "-".join(parts[:2])
    return zone


def _extract_last_segment(url_or_name: str) -> str:
    return (url_or_name or "").rstrip("/").split("/")[-1]


def _translate_gce_error(errors: list[dict[str, Any]], context: str = "") -> str:
    msgs: list[str] = []
    for e in errors:
        code = str(e.get("code") or "")
        msg = str(e.get("message") or code)
        if "GPUS_ALL_REGIONS" in msg or ("QUOTA_EXCEEDED" in code and "GPU" in msg.upper()):
            msgs.append(
                f"{msg}（提示：Google Cloud 免费试用账号未升级前默认 GPU 配额为 0；"
                "可先使用 CPU 算力套餐如 cpu-render-8/cpu-compute-22 跑渲染或仿真，"
                "或在 GCP Console 升级为正式结算账号后申请 GPU 配额——升级后仍优先消耗迎新赠金）"
            )
        elif "PREEMPTIBLE_CPUS" in msg:
            msgs.append(
                f"{msg}（提示：当前区域抢占式/Spot CPU 配额为 0，请取消勾选 Spot 改用按需实例，依然优先消耗迎新赠金）"
            )
        elif "QUOTA_EXCEEDED" in code:
            msgs.append(f"配额不足: {msg}")
        elif "ZONE_RESOURCE_POOL_EXHAUSTED" in code or "STOCKOUT" in code:
            msgs.append(f"当前可用区该机型资源暂满，请换一个 Zone（如 us-west1-b / asia-east1-a）或关闭 Spot 重试: {msg}")
        else:
            msgs.append(f"[{code}] {msg}" if code else msg)
    joined = "; ".join(msgs)
    return f"{context}: {joined}" if context else joined


def _wait_zone_operation(
    creds: Credentials,
    project_id: str,
    zone: str,
    op_name: str,
    timeout: float = 240.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    url = f"{COMPUTE_BASE}/projects/{project_id}/zones/{zone}/operations/{op_name}"
    while time.monotonic() < deadline:
        resp = request_with_retry(creds, "GET", url, timeout=15, max_retries=2, total_budget=15.0)
        if not resp.ok:
            raise RuntimeError(f"查询 Zone 操作失败 ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        if data.get("status") == "DONE":
            err = data.get("error") or {}
            if err.get("errors"):
                raise RuntimeError(_translate_gce_error(err["errors"]))
            return data
        time.sleep(2.0)
    raise TimeoutError(f"等待 GCE 操作 {op_name} 超时（>{timeout:.0f}s）")


def _wait_global_operation(
    creds: Credentials,
    project_id: str,
    op_name: str,
    timeout: float = 120.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    url = f"{COMPUTE_BASE}/projects/{project_id}/global/operations/{op_name}"
    while time.monotonic() < deadline:
        resp = request_with_retry(creds, "GET", url, timeout=15, max_retries=2, total_budget=15.0)
        if not resp.ok:
            raise RuntimeError(f"查询全局操作失败 ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        if data.get("status") == "DONE":
            err = data.get("error") or {}
            if err.get("errors"):
                raise RuntimeError(_translate_gce_error(err["errors"]))
            return data
        time.sleep(1.5)
    raise TimeoutError(f"等待全局操作 {op_name} 超时（>{timeout:.0f}s）")


def get_project_and_region_quotas(
    creds: Credentials, project_id: str, zone: str, timeout: float = 12.0, account_id: Optional[str] = None
) -> dict[str, Any]:
    """Fetch key CPU, GPU, IP, and SSD quotas from GCE project & region endpoints."""
    region = zone_to_region(zone)
    quotas: dict[str, dict[str, float]] = {}

    r_proj = request_with_retry(
        creds, "GET", f"{COMPUTE_BASE}/projects/{project_id}",
        account_id=account_id, timeout=timeout, max_retries=2, total_budget=15.0,
    )
    if r_proj.ok:
        for q in r_proj.json().get("quotas") or []:
            metric = str(q.get("metric") or "")
            if metric in ("GPUS_ALL_REGIONS",):
                quotas[metric] = {
                    "limit": float(q.get("limit") or 0),
                    "usage": float(q.get("usage") or 0),
                }

    r_reg = request_with_retry(
        creds, "GET", f"{COMPUTE_BASE}/projects/{project_id}/regions/{region}",
        account_id=account_id, timeout=timeout, max_retries=2, total_budget=15.0,
    )
    if r_reg.ok:
        important = {
            "CPUS",
            "CPUS_ALL_REGIONS",
            "C2_CPUS",
            "C3_CPUS",
            "N2_CPUS",
            "NVIDIA_T4_GPUS",
            "NVIDIA_L4_GPUS",
            "NVIDIA_A100_GPUS",
            "PREEMPTIBLE_CPUS",
            "PREEMPTIBLE_NVIDIA_T4_GPUS",
            "PREEMPTIBLE_NVIDIA_L4_GPUS",
            "IN_USE_ADDRESSES",
            "SSD_TOTAL_GB",
        }
        for q in r_reg.json().get("quotas") or []:
            metric = str(q.get("metric") or "")
            if metric in important or "GPU" in metric or "CPU" in metric:
                quotas[metric] = {
                    "limit": float(q.get("limit") or 0),
                    "usage": float(q.get("usage") or 0),
                }

    gpu_global = quotas.get("GPUS_ALL_REGIONS", {}).get("limit")
    preemptible_cpus = quotas.get("PREEMPTIBLE_CPUS", {}).get("limit")
    return {
        "region": region,
        "gpu_quota_available": (gpu_global is None or gpu_global > 0),
        "gpus_all_regions_limit": gpu_global,
        "spot_cpu_quota_available": (preemptible_cpus is None or preemptible_cpus > 0),
        "preemptible_cpus_limit": preemptible_cpus,
        "quotas": quotas,
    }


def _parse_instance_dict(raw: dict[str, Any]) -> dict[str, Any]:
    name = str(raw.get("name") or "")
    zone = _extract_last_segment(str(raw.get("zone") or ""))
    machine_type = _extract_last_segment(str(raw.get("machineType") or ""))
    status = str(raw.get("status") or "UNKNOWN")

    nat_ip = ""
    internal_ip = ""
    for nic in raw.get("networkInterfaces") or []:
        if not internal_ip:
            internal_ip = str(nic.get("networkIP") or "")
        for ac in nic.get("accessConfigs") or []:
            if ac.get("natIP"):
                nat_ip = str(ac["natIP"])
                break
        if nat_ip:
            break

    scheduling = raw.get("scheduling") or {}
    spot = (
        str(scheduling.get("provisioningModel") or "").upper() == "SPOT"
        or bool(scheduling.get("preemptible"))
    )
    max_run_sec = None
    mrd = scheduling.get("maxRunDuration") or {}
    if mrd.get("seconds"):
        try:
            max_run_sec = int(mrd["seconds"])
        except (TypeError, ValueError):
            pass

    accels = raw.get("guestAccelerators") or []
    accel_type = ""
    accel_count = 0
    if accels:
        accel_type = _extract_last_segment(str(accels[0].get("acceleratorType") or ""))
        accel_count = int(accels[0].get("acceleratorCount") or 1)

    disk_gb = 50
    disk_type = "pd-balanced"
    for d in raw.get("disks") or []:
        if d.get("boot"):
            disk_gb = int(d.get("diskSizeGb") or 50)
            break

    pricing = estimate_instance_hourly_usd(
        machine_type=machine_type,
        accelerator_type=accel_type,
        accelerator_count=accel_count,
        spot=spot,
        disk_gb=disk_gb,
        disk_type=disk_type,
        status=status,
    )

    hw_parts = [machine_type]
    if accel_count > 0 and accel_type:
        hw_parts.append(f"{accel_count}x {short_gpu_name(accel_type)}")
    if spot:
        hw_parts.append("Spot")

    return {
        "name": name,
        "id": str(raw.get("id") or ""),
        "zone": zone,
        "region": zone_to_region(zone),
        "machine_type": machine_type,
        "accelerator_type": accel_type,
        "accelerator_count": accel_count,
        "gpu_label": f"{accel_count}x {short_gpu_name(accel_type)}" if accel_count and accel_type else "",
        "hardware_label": " · ".join(hw_parts),
        "status": status,
        "spot": spot,
        "nat_ip": nat_ip,
        "internal_ip": internal_ip,
        "disk_gb": disk_gb,
        "max_run_seconds": max_run_sec,
        "creation_timestamp": raw.get("creationTimestamp"),
        "last_start_timestamp": raw.get("lastStartTimestamp"),
        "labels": raw.get("labels") or {},
        "managed_by_plugin": (raw.get("labels") or {}).get("managed-by") == "gcp-monitor",
        "compute_hourly_usd": pricing["compute_hourly_usd"],
        "disk_hourly_usd": pricing["disk_hourly_usd"],
        "total_hourly_usd": pricing["total_hourly_usd"],
    }


def list_instances(
    creds: Credentials, project_id: str, timeout: float = 15.0, account_id: Optional[str] = None
) -> list[dict[str, Any]]:
    """List all GCE VM instances across every zone in the project with Keep-Alive retry."""
    instances: list[dict[str, Any]] = []
    page_token: Optional[str] = None
    while True:
        params: dict[str, Any] = {"maxResults": 200}
        if page_token:
            params["pageToken"] = page_token
        try:
            resp = request_with_retry(
                creds,
                "GET",
                f"{COMPUTE_BASE}/projects/{project_id}/aggregated/instances",
                account_id=account_id,
                params=params,
                timeout=timeout,
                max_retries=2,
                total_budget=15.0,
            )
        except Exception as exc:
            raise RuntimeError(f"查询 GCE 实例列表失败: {format_network_error(exc)}") from exc
        if not resp.ok:
            raise RuntimeError(f"查询 GCE 实例列表失败 ({resp.status_code}): {resp.text[:400]}")
        data = resp.json()
        for zone_payload in (data.get("items") or {}).values():
            for raw in zone_payload.get("instances") or []:
                instances.append(_parse_instance_dict(raw))
        page_token = data.get("nextPageToken")
        if not page_token:
            break

    # Put RUNNING instances first, then PROVISIONING/STAGING, then TERMINATED
    order = {"RUNNING": 0, "STAGING": 1, "PROVISIONING": 2, "STOPPING": 3, "TERMINATED": 4}
    instances.sort(key=lambda x: (order.get(x["status"], 9), x["name"]))
    return instances


def get_instance(
    creds: Credentials, project_id: str, zone: str, instance_name: str, timeout: float = 12.0, account_id: Optional[str] = None
) -> dict[str, Any]:
    resp = request_with_retry(
        creds, "GET", f"{COMPUTE_BASE}/projects/{project_id}/zones/{zone}/instances/{instance_name}",
        account_id=account_id, timeout=timeout, max_retries=2, total_budget=12.0,
    )
    if not resp.ok:
        raise RuntimeError(f"获取实例 {instance_name} 详情失败 ({resp.status_code}): {resp.text[:300]}")
    return _parse_instance_dict(resp.json())


def ensure_ssh_firewall(creds: Credentials, project_id: str) -> None:
    """Ensure a VPC firewall rule allows TCP/22 SSH for instances tagged with gcp-monitor-ssh."""
    fw_url = f"{COMPUTE_BASE}/projects/{project_id}/global/firewalls/{SSH_FIREWALL_NAME}"
    r_get = request_with_retry(creds, "GET", fw_url, timeout=10, max_retries=2, total_budget=12.0)
    if r_get.ok:
        return
    if r_get.status_code != 404:
        logger.debug("Firewall check returned %s: %s", r_get.status_code, r_get.text[:200])
        return

    body = {
        "name": SSH_FIREWALL_NAME,
        "description": "Allow SSH (TCP/22) for Antigravity gcp-monitor managed compute VMs",
        "network": f"projects/{project_id}/global/networks/default",
        "direction": "INGRESS",
        "priority": 1000,
        "sourceRanges": ["0.0.0.0/0"],
        "targetTags": [SSH_NETWORK_TAG],
        "allowed": [{"IPProtocol": "tcp", "ports": ["22"]}],
    }
    sess = get_authorized_session(creds)
    r_ins = sess.post(
        f"{COMPUTE_BASE}/projects/{project_id}/global/firewalls",
        json=body,
        timeout=15,
    )
    if r_ins.ok:
        op_name = r_ins.json().get("name")
        if op_name:
            _wait_global_operation(creds, project_id, op_name, timeout=60)
    elif r_ins.status_code != 409:
        logger.warning("Could not create SSH firewall rule (%s): %s", r_ins.status_code, r_ins.text[:250])


def ensure_instance_ssh_key(
    creds: Credentials, project_id: str, zone: str, instance_name: str, ssh_user: str = DEFAULT_SSH_USER
) -> None:
    """Add gcp-monitor's managed SSH public key to an existing VM's metadata if missing."""
    _, pub_line = ensure_ssh_keypair()
    target_entry = f"{ssh_user}:{pub_line}"

    sess = get_authorized_session(creds)
    url = f"{COMPUTE_BASE}/projects/{project_id}/zones/{zone}/instances/{instance_name}"
    resp = request_with_retry(creds, "GET", url, timeout=12, max_retries=2, total_budget=12.0)
    if not resp.ok:
        raise RuntimeError(f"读取实例元数据失败 ({resp.status_code}): {resp.text[:300]}")
    raw = resp.json()
    metadata = raw.get("metadata") or {}
    fingerprint = metadata.get("fingerprint")
    items = list(metadata.get("items") or [])

    existing_ssh_item = None
    for it in items:
        if it.get("key") == "ssh-keys":
            existing_ssh_item = it
            break

    if existing_ssh_item:
        val = str(existing_ssh_item.get("value") or "")
        if pub_line in val:
            return
        new_val = (val.rstrip() + "\n" + target_entry).strip()
        existing_ssh_item["value"] = new_val
    else:
        items.append({"key": "ssh-keys", "value": target_entry})

    r_set = sess.post(
        f"{url}/setMetadata",
        json={"fingerprint": fingerprint, "items": items},
        timeout=15,
    )
    if not r_set.ok:
        raise RuntimeError(f"写入 SSH 公钥元数据失败 ({r_set.status_code}): {r_set.text[:300]}")
    op_name = r_set.json().get("name")
    if op_name:
        _wait_zone_operation(creds, project_id, zone, op_name, timeout=60)


def _resolve_source_image(creds: Credentials, has_gpu: bool) -> str:
    candidates = (
        [
            "projects/deeplearning-platform-release/global/images/family/common-cu124-ubuntu-2204",
            "projects/deeplearning-platform-release/global/images/family/common-cu121-ubuntu-2204",
            "projects/ubuntu-os-cloud/global/images/family/ubuntu-2204-lts",
        ]
        if has_gpu
        else [
            "projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64",
            "projects/ubuntu-os-cloud/global/images/family/ubuntu-2204-lts",
        ]
    )
    for fam in candidates:
        try:
            r = request_with_retry(creds, "GET", f"{COMPUTE_BASE}/{fam}", timeout=10, max_retries=1, total_budget=10.0)
            if r.ok and r.json().get("selfLink"):
                return str(r.json()["selfLink"])
        except Exception:
            continue
    return candidates[-1]


def _sanitize_instance_name(name: str) -> str:
    clean = re.sub(r"[^a-z0-9-]+", "-", (name or "").lower()).strip("-")
    if not clean or not clean[0].isalpha():
        clean = f"agy-{clean}" if clean else f"agy-compute-{int(time.time()) % 100000}"
    return clean[:63].rstrip("-")


def create_instance(
    creds: Credentials,
    project_id: str,
    zone: str,
    preset: str = "cpu-render-8",
    name: str = "",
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
    ssh_user: str = DEFAULT_SSH_USER,
) -> dict[str, Any]:
    """Provision a new GCE VM configured for SSH/SFTP execution and cost safety."""
    resolved = resolve_preset(preset) if preset else None
    raw_mt = (machine_type or (resolved["machine_type"] if resolved else "") or "n2-standard-8").strip()
    raw_acc_type = (accelerator_type or (resolved["accelerator_type"] if resolved else "") or "").strip()
    raw_acc_cnt = int(accelerator_count if accelerator_count else (resolved["accelerator_count"] if resolved else 0))
    raw_disk_type = (resolved.get("default_disk_type") if (resolved and disk_type == "pd-balanced") else disk_type) or "pd-balanced"

    mt, acc_type, acc_cnt, disk_type, spec_warnings = normalize_machine_spec(
        raw_mt, raw_acc_type, raw_acc_cnt, raw_disk_type
    )
    for w in spec_warnings:
        logger.info("Machine spec normalized: %s", w)

    has_gpu = bool(acc_type and acc_cnt > 0)
    inst_name = _sanitize_instance_name(name or f"agy-{preset or mt}-{int(time.time()) % 10000}")
    _, pub_line = ensure_ssh_keypair()
    ensure_ssh_firewall(creds, project_id)

    sess = get_authorized_session(creds)
    source_image = _resolve_source_image(creds, has_gpu=has_gpu)

    metadata_items = [
        {"key": "ssh-keys", "value": f"{ssh_user}:{pub_line}"},
    ]
    if has_gpu:
        metadata_items.append({"key": "install-nvidia-driver", "value": "True"})

    script_lines = ["#!/bin/bash", "set -e"]
    if startup_packages:
        apt_pkgs = " ".join(re.sub(r"[^a-zA-Z0-9.+_-]", "", p) for p in startup_packages if p.strip())
        if apt_pkgs:
            script_lines.append("export DEBIAN_FRONTEND=noninteractive")
            script_lines.append(f"apt-get update -y && apt-get install -y {apt_pkgs}")
    if startup_script.strip():
        script_lines.append(startup_script.strip())
    if len(script_lines) > 2:
        metadata_items.append({"key": "startup-script", "value": "\n".join(script_lines)})

    scheduling: dict[str, Any] = {
        "automaticRestart": not spot,
        "onHostMaintenance": "TERMINATE" if (spot or has_gpu) else "MIGRATE",
    }
    if spot:
        scheduling["provisioningModel"] = "SPOT"
        scheduling["instanceTerminationAction"] = "DELETE" if auto_delete_on_max_run else "STOP"
    if max_run_minutes and max_run_minutes > 0:
        scheduling["maxRunDuration"] = {"seconds": str(int(max_run_minutes) * 60)}
        scheduling["instanceTerminationAction"] = "DELETE" if auto_delete_on_max_run else "STOP"

    body: dict[str, Any] = {
        "name": inst_name,
        "machineType": f"zones/{zone}/machineTypes/{mt}",
        "labels": {"managed-by": "gcp-monitor"},
        "tags": {"items": [SSH_NETWORK_TAG]},
        "disks": [
            {
                "boot": True,
                "autoDelete": True,
                "initializeParams": {
                    "sourceImage": source_image,
                    "diskSizeGb": str(max(20, int(disk_size_gb))),
                    "diskType": f"zones/{zone}/diskTypes/{disk_type}",
                },
            }
        ],
        "networkInterfaces": [
            {
                "network": f"projects/{project_id}/global/networks/default",
                "accessConfigs": [{"type": "ONE_TO_ONE_NAT", "name": "External NAT"}],
            }
        ],
        "scheduling": scheduling,
        "metadata": {"items": metadata_items},
    }
    if has_gpu:
        body["guestAccelerators"] = [
            {
                "acceleratorType": f"zones/{zone}/acceleratorTypes/{acc_type}",
                "acceleratorCount": acc_cnt,
            }
        ]
    if enable_gcs_scope:
        body["serviceAccounts"] = [
            {
                "email": "default",
                "scopes": [
                    "https://www.googleapis.com/auth/devstorage.read_write",
                    "https://www.googleapis.com/auth/logging.write",
                    "https://www.googleapis.com/auth/monitoring.write",
                ],
            }
        ]

    resp = sess.post(
        f"{COMPUTE_BASE}/projects/{project_id}/zones/{zone}/instances",
        json=body,
        timeout=30,
    )
    if not resp.ok:
        try:
            err_json = resp.json().get("error", {})
            if err_json.get("errors"):
                raise RuntimeError(_translate_gce_error(err_json["errors"], "创建实例失败"))
        except ValueError:
            pass
        raise RuntimeError(f"创建实例失败 ({resp.status_code}): {resp.text[:400]}")

    op_name = resp.json().get("name")
    if op_name:
        _wait_zone_operation(creds, project_id, zone, op_name, timeout=240)

    inst = get_instance(creds, project_id, zone, inst_name)
    if spec_warnings:
        inst["warnings"] = spec_warnings
    return inst


def start_instance(creds: Credentials, project_id: str, zone: str, instance_name: str) -> dict[str, Any]:
    sess = get_authorized_session(creds)
    resp = sess.post(
        f"{COMPUTE_BASE}/projects/{project_id}/zones/{zone}/instances/{instance_name}/start",
        json={},
        timeout=20,
    )
    if not resp.ok:
        raise RuntimeError(f"启动实例 {instance_name} 失败 ({resp.status_code}): {resp.text[:300]}")
    op_name = resp.json().get("name")
    if op_name:
        _wait_zone_operation(creds, project_id, zone, op_name, timeout=180)
    return get_instance(creds, project_id, zone, instance_name)


def stop_instance(creds: Credentials, project_id: str, zone: str, instance_name: str) -> dict[str, Any]:
    sess = get_authorized_session(creds)
    resp = sess.post(
        f"{COMPUTE_BASE}/projects/{project_id}/zones/{zone}/instances/{instance_name}/stop",
        json={},
        timeout=20,
    )
    if not resp.ok:
        raise RuntimeError(f"停机实例 {instance_name} 失败 ({resp.status_code}): {resp.text[:300]}")
    op_name = resp.json().get("name")
    if op_name:
        _wait_zone_operation(creds, project_id, zone, op_name, timeout=180)
    return get_instance(creds, project_id, zone, instance_name)


def delete_instance(creds: Credentials, project_id: str, zone: str, instance_name: str) -> dict[str, Any]:
    sess = get_authorized_session(creds)
    resp = sess.delete(
        f"{COMPUTE_BASE}/projects/{project_id}/zones/{zone}/instances/{instance_name}",
        timeout=20,
    )
    if not resp.ok:
        raise RuntimeError(f"删除实例 {instance_name} 失败 ({resp.status_code}): {resp.text[:300]}")
    op_name = resp.json().get("name")
    if op_name:
        _wait_zone_operation(creds, project_id, zone, op_name, timeout=240)
    return {"name": instance_name, "zone": zone, "status": "DELETED"}


def build_gcp_console_url(project_id: str, zone: str = "", instance_name: str = "") -> str:
    if instance_name and zone:
        return (
            f"https://console.cloud.google.com/compute/instancesDetail/zones/"
            f"{zone}/instances/{instance_name}?project={project_id}"
        )
    return f"https://console.cloud.google.com/compute/instances?project={project_id}"
