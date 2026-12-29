"""Google Cloud Storage (GCS) bucket mount helper via gcsfuse (GCP equivalent of Colab Drive mount)."""

from __future__ import annotations

import logging
import re
import shlex
from typing import Any, Optional

from google.auth.credentials import Credentials

from auth_manager import format_network_error, request_with_retry
from ssh_executor import run_ssh_command

logger = logging.getLogger("gcp-monitor.gcs-mount")

DEFAULT_GCS_MOUNT_PATH = "/mnt/gcs"
GCS_JSON_API = "https://storage.googleapis.com/storage/v1"

_SAFE_MOUNT_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]+$")
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$")


def normalize_mount_path(raw: str = DEFAULT_GCS_MOUNT_PATH) -> str:
    p = (raw or DEFAULT_GCS_MOUNT_PATH).strip().replace("\\", "/")
    if not p:
        p = DEFAULT_GCS_MOUNT_PATH
    if not p.startswith("/"):
        p = f"/mnt/{p.lstrip('./')}"
    p = re.sub(r"/{2,}", "/", p).rstrip("/") or DEFAULT_GCS_MOUNT_PATH
    if ".." in p.split("/") or not _SAFE_MOUNT_PATH_RE.match(p):
        raise ValueError(f"无效的挂载路径 '{raw}'，请使用类似 /mnt/gcs 的路径")
    return p


def validate_bucket_name(raw_bucket: str) -> str:
    b = (raw_bucket or "").strip()
    if b.startswith("gs://"):
        b = b[5:]
    b = b.split("/", 1)[0].strip()
    if not b or not _BUCKET_RE.match(b) or ".." in b:
        raise ValueError(f"无效的 GCS 存储桶名称 '{raw_bucket}'（应为小写字母、数字、连字符或点，不含 gs:// 路径）")
    return b


def list_gcs_buckets(
    creds: Credentials,
    project_id: str,
    account_id: Optional[str] = None,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    """List GCS buckets in the target project with Keep-Alive reuse and retry."""
    try:
        resp = request_with_retry(
            creds,
            "GET",
            f"{GCS_JSON_API}/b",
            account_id=account_id,
            params={"project": project_id, "maxResults": 100},
            timeout=timeout,
            max_retries=2,
            total_budget=12.0,
        )
    except Exception as exc:
        raise RuntimeError(f"列出 GCS 存储桶失败: {format_network_error(exc)}") from exc

    if not resp.ok:
        if resp.status_code == 403 and "SERVICE_DISABLED" in resp.text:
            raise RuntimeError(
                f"项目 {project_id} 尚未启用 Cloud Storage API（storage.googleapis.com），"
                f"请访问：https://console.cloud.google.com/apis/library/storage.googleapis.com?project={project_id}"
            )
        if resp.status_code == 403:
            raise RuntimeError(
                "当前服务账号缺少查看 GCS 存储桶权限（需 Storage Object Viewer 或 Storage Admin 角色）。"
            )
        raise RuntimeError(f"列出 GCS 存储桶失败 ({resp.status_code}): {resp.text[:260]}")

    items = resp.json().get("items") or []
    return [
        {
            "name": str(it.get("name") or ""),
            "location": str(it.get("location") or ""),
            "storage_class": str(it.get("storageClass") or ""),
        }
        for it in items
        if it.get("name")
    ]


def build_gcsfuse_mount_command(
    bucket: str,
    mount_path: str = DEFAULT_GCS_MOUNT_PATH,
    read_only: bool = False,
) -> str:
    clean_bucket = validate_bucket_name(bucket)
    clean_path = normalize_mount_path(mount_path)
    q_bucket = shlex.quote(clean_bucket)
    q_path = shlex.quote(clean_path)
    ro_flag = "-o ro " if read_only else ""

    return f"""set -e
if ! command -v gcsfuse >/dev/null 2>&1; then
  echo "[gcp-monitor] Installing official gcsfuse..."
  export DEBIAN_FRONTEND=noninteractive
  sudo apt-get update -y >/dev/null
  sudo apt-get install -y curl gnupg lsb-release fuse >/dev/null
  GCSFUSE_REPO="gcsfuse-$(lsb_release -c -s)"
  echo "deb [signed-by=/usr/share/keyrings/cloud.google.asc] https://packages.cloud.google.com/apt $GCSFUSE_REPO main" | sudo tee /etc/apt/sources.list.d/gcsfuse.list >/dev/null
  curl -fsSL https://packages.cloud.google.com/apt/doc/apt-key.gpg | sudo tee /usr/share/keyrings/cloud.google.asc >/dev/null
  sudo apt-get update -y >/dev/null
  sudo apt-get install -y gcsfuse >/dev/null
fi
sudo mkdir -p {q_path}
sudo chown "$(id -u):$(id -g)" {q_path}
if mountpoint -q {q_path}; then
  echo "[gcp-monitor] Already mounted at {clean_path}"
  exit 0
fi
gcsfuse --implicit-dirs {ro_flag}{q_bucket} {q_path}
if mountpoint -q {q_path}; then
  echo "[gcp-monitor] Mounted gs://{clean_bucket} -> {clean_path}"
  ls -la {q_path} | head -n 10 || true
else
  echo "[gcp-monitor] Mount check failed for {clean_path}" >&2
  exit 1
fi
"""


def mount_gcs_on_vm(
    host_ip: str,
    bucket: str,
    mount_path: str = DEFAULT_GCS_MOUNT_PATH,
    read_only: bool = False,
    timeout: float = 180.0,
) -> dict[str, Any]:
    clean_bucket = validate_bucket_name(bucket)
    clean_path = normalize_mount_path(mount_path)
    cmd = build_gcsfuse_mount_command(clean_bucket, clean_path, read_only=read_only)
    res = run_ssh_command(host_ip, cmd, timeout=timeout)
    if not res["ok"]:
        err_detail = (res.get("stderr") or res.get("stdout") or "").strip()
        if "403" in err_detail or "insufficient" in err_detail.lower() or "forbidden" in err_detail.lower():
            raise RuntimeError(
                f"挂载 gs://{clean_bucket} 失败（权限不足）。请确认创建实例时勾选了「允许 GCS 读写」，"
                f"或为 VM 绑定具备 Storage 权限的服务账号。原始错误：{err_detail[:220]}"
            )
        raise RuntimeError(f"挂载 gs://{clean_bucket} 失败: {err_detail[:300]}")
    return {
        "ok": True,
        "bucket": clean_bucket,
        "mount_path": clean_path,
        "read_only": read_only,
        "output": res.get("stdout", ""),
    }


def unmount_gcs_on_vm(
    host_ip: str,
    mount_path: str = DEFAULT_GCS_MOUNT_PATH,
    timeout: float = 30.0,
) -> dict[str, Any]:
    clean_path = normalize_mount_path(mount_path)
    q_path = shlex.quote(clean_path)
    cmd = f"if mountpoint -q {q_path}; then fusermount -u {q_path} || sudo umount {q_path}; fi; echo UNMOUNTED"
    res = run_ssh_command(host_ip, cmd, timeout=timeout)
    if not res["ok"]:
        raise RuntimeError(f"卸载 {clean_path} 失败: {(res.get('stderr') or res.get('stdout'))[:200]}")
    return {"ok": True, "mount_path": clean_path}
