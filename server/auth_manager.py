"""Multi-mode Google Cloud authentication (Service Account, OAuth2, ADC) + SSH keypair manager."""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Optional

import keyring
import requests
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from google.auth import default as google_auth_default
from google.auth.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials as OAuthCredentials
from google_auth_oauthlib.flow import InstalledAppFlow

from settings import (
    ensure_account_entry,
    get_active_account_id,
    get_data_dir,
    load_settings,
    normalize_account_id,
    resolve_account_id,
    update_settings,
)

logger = logging.getLogger("gcp-monitor.auth")

KEYRING_SERVICE = "gcp-monitor-accounts"
KEYRING_MASTER_USER = "__fernet_master_key__"
GCP_SCOPES = [
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "openid",
]
OOB_REDIRECT_URI = "http://localhost"

_auth_lock = threading.Lock()
_pending_flow: Optional[InstalledAppFlow] = None
_pending_client_config: Optional[dict[str, Any]] = None
_pending_label: str = ""


def _credentials_dir() -> Path:
    d = get_data_dir() / "credentials"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _get_or_create_master_key() -> bytes:
    """Store a compact 44-byte Fernet key in OS keyring (safe under Windows 2560-byte CredWrite limit)."""
    key_file = _credentials_dir() / ".master.key"
    try:
        stored = keyring.get_password(KEYRING_SERVICE, KEYRING_MASTER_USER)
        if stored:
            return stored.encode("ascii")
    except Exception as exc:
        logger.debug("Keyring master key read skipped: %s", exc)

    if key_file.is_file():
        return key_file.read_bytes().strip()

    new_key = Fernet.generate_key()
    try:
        keyring.set_password(KEYRING_SERVICE, KEYRING_MASTER_USER, new_key.decode("ascii"))
    except Exception as exc:
        logger.warning("OS keyring unavailable for master key (%s), falling back to local key file", exc)
        key_file.write_bytes(new_key)
        try:
            os.chmod(key_file, 0o600)
        except OSError:
            pass
    return new_key


def _read_keyring(account_id: str) -> Optional[str]:
    key = normalize_account_id(account_id)
    if not key:
        return None
    enc_path = _credentials_dir() / f"{key}.enc"
    if enc_path.is_file():
        try:
            fernet = Fernet(_get_or_create_master_key())
            return fernet.decrypt(enc_path.read_bytes()).decode("utf-8")
        except Exception as exc:
            logger.warning("Failed decrypting credential file for %s: %s", key, exc)
            return None
    try:
        return keyring.get_password(KEYRING_SERVICE, key)
    except Exception as exc:
        logger.warning("Keyring read failed for %s: %s", key, exc)
        return None


def _write_keyring(account_id: str, payload: str) -> None:
    key = normalize_account_id(account_id)
    if not key:
        raise ValueError("account_id cannot be empty")
    fernet = Fernet(_get_or_create_master_key())
    token = fernet.encrypt(payload.encode("utf-8"))
    enc_path = _credentials_dir() / f"{key}.enc"
    enc_path.write_bytes(token)
    try:
        os.chmod(enc_path, 0o600)
    except OSError:
        pass
    # Clean up any legacy direct keyring entry for this account
    try:
        keyring.delete_password(KEYRING_SERVICE, key)
    except Exception:
        pass


def _delete_keyring(account_id: str) -> None:
    key = normalize_account_id(account_id)
    if not key:
        return
    enc_path = _credentials_dir() / f"{key}.enc"
    if enc_path.is_file():
        try:
            enc_path.unlink()
        except OSError:
            pass
    try:
        keyring.delete_password(KEYRING_SERVICE, key)
    except keyring.errors.KeyringError:
        pass
    except Exception as exc:
        logger.debug("Keyring delete ignored for %s: %s", key, exc)


def ensure_ssh_keypair() -> tuple[Path, str]:
    """Ensure a persistent Ed25519 SSH keypair exists in PLUGIN_DATA/ssh/."""
    ssh_dir = get_data_dir() / "ssh"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    priv_path = ssh_dir / "id_ed25519"
    pub_path = ssh_dir / "id_ed25519.pub"

    if priv_path.exists() and pub_path.exists():
        return priv_path, pub_path.read_text(encoding="utf-8").strip()

    key = ed25519.Ed25519PrivateKey.generate()
    priv_bytes = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_bytes = key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    )
    pub_line = pub_bytes.decode("utf-8") + " gcp-monitor@antigravity"
    priv_path.write_bytes(priv_bytes)
    pub_path.write_text(pub_line + "\n", encoding="utf-8")
    try:
        os.chmod(priv_path, 0o600)
    except OSError:
        pass
    return priv_path, pub_line


def _credentials_from_stored_json(raw_json: str) -> tuple[Credentials, str, str]:
    """Parse stored credential JSON (service_account or authorized_user) into Credentials.

    Returns (creds, auth_type, default_project_id).
    """
    info = json.loads(raw_json)
    ctype = info.get("type")
    if ctype == "service_account":
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=GCP_SCOPES
        )
        return creds, "service_account", str(info.get("project_id") or "")

    # Authorized user OAuth2 JSON
    creds = OAuthCredentials.from_authorized_user_info(info, scopes=GCP_SCOPES)
    return creds, "oauth2", str(info.get("quota_project_id") or "")


def _refresh_if_needed(creds: Credentials) -> Credentials:
    if not creds.valid:
        creds.refresh(Request())
    return creds


def _read_json_input(raw_or_path: str, not_found_label: str) -> dict[str, Any]:
    raw = raw_or_path.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'") and not raw[1:-1].lstrip().startswith("{"):
        raw = raw[1:-1].strip()
    if not raw.startswith("{"):
        p = Path(raw).expanduser()
        if not p.is_file():
            raise ValueError(f"{not_found_label}: {p}")
        raw = p.read_text(encoding="utf-8-sig")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 格式解析失败: {exc}") from exc


def save_service_account_json(
    json_text_or_path: str, label: str = "", make_active: bool = True
) -> dict[str, Any]:
    """Validate and save a Google Cloud Service Account JSON key into encrypted local storage."""
    info = _read_json_input(json_text_or_path, "找不到服务账号密钥文件")
    if info.get("type") != "service_account" or not info.get("private_key") or not info.get("client_email"):
        raise ValueError("无效的 Service Account JSON（缺少 type=service_account / client_email / private_key）")

    creds = service_account.Credentials.from_service_account_info(info, scopes=GCP_SCOPES)
    try:
        _refresh_if_needed(creds)
    except Exception as exc:
        raise RuntimeError(f"Google 密钥验证/换取 Token 失败（请检查网络代理或系统时间是否准确）: {exc}") from exc

    client_email = str(info["client_email"])
    project_id = str(info.get("project_id") or "")
    aid = normalize_account_id(client_email)
    _write_keyring(aid, json.dumps(info, ensure_ascii=False))
    ensure_account_entry(
        aid,
        email=client_email,
        auth_type="service_account",
        project_id=project_id,
        make_active=make_active,
    )
    if label.strip():
        rename_account(aid, label.strip())

    if project_id:
        def _set_proj(s: dict[str, Any]) -> dict[str, Any]:
            b = s.get("accounts", {}).get(aid)
            if isinstance(b, dict):
                b["project_id"] = project_id
            return s
        update_settings(_set_proj)

    return {"account_id": aid, "email": client_email, "project_id": project_id, "auth_type": "service_account"}


def import_adc_credentials(label: str = "") -> dict[str, Any]:
    """Detect and import Application Default Credentials (gcloud ADC or GOOGLE_APPLICATION_CREDENTIALS)."""
    creds, detected_project = google_auth_default(scopes=GCP_SCOPES)
    _refresh_if_needed(creds)

    email = getattr(creds, "service_account_email", None) or _fetch_userinfo_email(creds) or "adc-user"
    aid = normalize_account_id(f"adc_{email}")
    auth_type = "service_account" if isinstance(creds, service_account.Credentials) else "adc"

    if hasattr(creds, "to_json"):
        payload = creds.to_json()
    else:
        gac = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        if gac and Path(gac).is_file():
            payload = Path(gac).read_text(encoding="utf-8")
        else:
            adc_path = _find_adc_file()
            if adc_path is None:
                raise ValueError("未找到可序列化的 ADC 凭据文件")
            payload = adc_path.read_text(encoding="utf-8")

    _write_keyring(aid, payload)
    ensure_account_entry(
        aid,
        email=email,
        auth_type=auth_type,
        project_id=detected_project or "",
        make_active=True,
    )
    if label.strip():
        rename_account(aid, label.strip())
    return {"account_id": aid, "email": email, "project_id": detected_project or "", "auth_type": auth_type}


def _find_adc_file() -> Optional[Path]:
    candidates = [
        Path(os.environ.get("APPDATA", "")) / "gcloud" / "application_default_credentials.json",
        Path.home() / ".config" / "gcloud" / "application_default_credentials.json",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return None


def begin_oauth_flow(client_json_text_or_path: str, label: str = "") -> str:
    """Start an OAuth2 InstalledApp flow from a user-provided OAuth Desktop Client JSON."""
    global _pending_flow, _pending_client_config, _pending_label
    cfg = _read_json_input(client_json_text_or_path, "找不到 OAuth 客户端配置文件")
    if "installed" not in cfg and "web" not in cfg:
        raise ValueError("无效的 OAuth Client JSON（需要包含 installed 或 web 字段，建议创建 Desktop app 类型）")

    with _auth_lock:
        flow = InstalledAppFlow.from_client_config(cfg, scopes=GCP_SCOPES, redirect_uri=OOB_REDIRECT_URI)
        auth_url, _ = flow.authorization_url(prompt="consent", access_type="offline")
        _pending_flow = flow
        _pending_client_config = cfg
        _pending_label = label.strip()
        return auth_url


def complete_oauth_flow(code_or_redirect_url: str) -> dict[str, Any]:
    """Exchange authorization code or full localhost redirect URL for OAuth2 tokens."""
    global _pending_flow, _pending_client_config, _pending_label
    with _auth_lock:
        if _pending_flow is None:
            raise ValueError("请先点击「1. 打开 Google 授权页」生成授权链接")
        flow = _pending_flow
        label = _pending_label

    raw = code_or_redirect_url.strip()
    if "code=" in raw:
        from urllib.parse import parse_qs, urlparse
        qs = parse_qs(urlparse(raw).query)
        code = (qs.get("code") or [""])[0]
    else:
        code = raw
    if not code:
        raise ValueError("授权码不能为空")

    flow.fetch_token(code=code)
    creds = flow.credentials
    email = _fetch_userinfo_email(creds) or "google-user"
    aid = normalize_account_id(email)
    _write_keyring(aid, creds.to_json())
    ensure_account_entry(aid, email=email, auth_type="oauth2", make_active=True)
    if label:
        rename_account(aid, label)

    with _auth_lock:
        _pending_flow = None
        _pending_client_config = None
        _pending_label = ""

    return {"account_id": aid, "email": email, "auth_type": "oauth2"}


def _fetch_userinfo_email(creds: Credentials) -> Optional[str]:
    try:
        sess = AuthorizedSession(creds)
        resp = sess.get("https://www.googleapis.com/oauth2/v2/userinfo", timeout=8)
        if resp.ok:
            return resp.json().get("email")
    except Exception:
        pass
    return None


def load_credentials_for_account(
    account: str = "",
) -> tuple[Optional[Credentials], Optional[str], Optional[str]]:
    """Return (credentials, error_message, resolved_account_id)."""
    settings = load_settings()
    aid = resolve_account_id(settings, account) if account else get_active_account_id(settings)
    if not aid:
        # Check if ADC exists on disk as zero-config fallback
        if os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or _find_adc_file():
            try:
                res = import_adc_credentials()
                aid = res["account_id"]
            except Exception as exc:
                return None, f"未登录 Google Cloud（ADC 自动导入失败: {exc}）", None
        else:
            return None, "尚未配置 Google Cloud 凭据（支持 Service Account JSON、OAuth2 或 gcloud ADC）", None

    stored = _read_keyring(aid)
    if not stored:
        return None, f"凭据已丢失，请重新授权账号 {aid}", aid

    try:
        creds, auth_type, _ = _credentials_from_stored_json(stored)
        was_valid = creds.valid
        _refresh_if_needed(creds)
        if not was_valid and auth_type != "service_account" and hasattr(creds, "to_json"):
            _write_keyring(aid, creds.to_json())
        return creds, None, aid
    except Exception as exc:
        logger.warning("Credential refresh failed for %s: %s", aid, exc)
        return None, f"凭据刷新失败: {exc}", aid


def switch_account(account_id: str) -> str:
    settings = load_settings()
    resolved = resolve_account_id(settings, account_id)
    if not resolved:
        raise ValueError(f"未找到账号配置: {account_id}")
    update_settings(lambda s: {**s, "active_account_id": resolved})
    return resolved


def rename_account(account_id: str, label: str) -> None:
    clean = label.strip()[:40]

    def _mutate(s: dict[str, Any]) -> dict[str, Any]:
        bucket = s.get("accounts", {}).get(account_id)
        if isinstance(bucket, dict):
            bucket["label"] = clean
        return s

    update_settings(_mutate)


def sign_out(account_id: Optional[str] = None) -> None:
    settings = load_settings()
    target = resolve_account_id(settings, account_id) if account_id else get_active_account_id(settings)
    if not target:
        return
    _delete_keyring(target)

    def _mutate(s: dict[str, Any]) -> dict[str, Any]:
        accounts = s.get("accounts") or {}
        accounts.pop(target, None)
        if s.get("active_account_id") == target:
            s["active_account_id"] = next(iter(accounts), None)
        return s

    update_settings(_mutate)


def list_accessible_projects(creds: Credentials, timeout: float = 10.0) -> list[dict[str, Any]]:
    """List ACTIVE GCP projects accessible by the credentials."""
    sess = AuthorizedSession(creds)
    resp = sess.get(
        "https://cloudresourcemanager.googleapis.com/v1/projects",
        params={"filter": "lifecycleState:ACTIVE", "pageSize": 50},
        timeout=timeout,
    )
    if not resp.ok:
        logger.warning("Projects list failed (%s): %s", resp.status_code, resp.text[:300])
        return []
    items = resp.json().get("projects") or []
    return [
        {
            "project_id": str(p.get("projectId") or ""),
            "name": str(p.get("name") or p.get("projectId") or ""),
            "project_number": str(p.get("projectNumber") or ""),
        }
        for p in items
        if p.get("projectId")
    ]


def _is_service_enabled(
    sess: AuthorizedSession, project_id: str, service_name: str, timeout: float = 10.0
) -> Optional[bool]:
    try:
        resp = sess.get(
            f"https://serviceusage.googleapis.com/v1/projects/{project_id}/services/{service_name}",
            timeout=timeout,
        )
        if resp.ok:
            return resp.json().get("state") == "ENABLED"
    except Exception as exc:
        logger.debug("ServiceUsage check skipped for %s: %s", service_name, exc)
    return None


def get_project_billing_and_api_status(
    creds: Credentials, project_id: str, timeout: float = 10.0
) -> dict[str, Any]:
    """Check whether Compute Engine API, Cloud Billing API, and Billing linkage are enabled."""
    sess = AuthorizedSession(creds)
    compute_enabled = _is_service_enabled(sess, project_id, "compute.googleapis.com", timeout=timeout)
    billing_api_enabled = _is_service_enabled(sess, project_id, "cloudbilling.googleapis.com", timeout=timeout)
    billing_enabled: Optional[bool] = None
    billing_account_name: str = ""
    billing_display_name: str = ""
    billing_open: Optional[bool] = None

    try:
        r_bill = sess.get(
            f"https://cloudbilling.googleapis.com/v1/projects/{project_id}/billingInfo",
            timeout=timeout,
        )
        if r_bill.ok:
            billing_api_enabled = True
            binfo = r_bill.json()
            billing_enabled = bool(binfo.get("billingEnabled"))
            billing_account_name = str(binfo.get("billingAccountName") or "")
            if billing_account_name:
                r_ba = sess.get(
                    f"https://cloudbilling.googleapis.com/v1/{billing_account_name}",
                    timeout=timeout,
                )
                if r_ba.ok:
                    ba = r_ba.json()
                    billing_display_name = str(ba.get("displayName") or "")
                    billing_open = ba.get("open")
        elif r_bill.status_code == 403 and "SERVICE_DISABLED" in r_bill.text:
            billing_api_enabled = False
    except Exception as exc:
        logger.debug("CloudBilling check skipped: %s", exc)

    return {
        "compute_api_enabled": compute_enabled,
        "billing_api_enabled": billing_api_enabled,
        "billing_enabled": billing_enabled,
        "billing_account_name": billing_account_name,
        "billing_display_name": billing_display_name,
        "billing_open": billing_open,
    }


def enable_project_api(
    creds: Credentials, project_id: str, service_name: str, timeout: float = 30.0
) -> dict[str, Any]:
    """Enable a Google Cloud service API (e.g. compute.googleapis.com or cloudbilling.googleapis.com)."""
    sess = AuthorizedSession(creds)
    resp = sess.post(
        f"https://serviceusage.googleapis.com/v1/projects/{project_id}/services/{service_name}:enable",
        json={},
        timeout=timeout,
    )
    if not resp.ok:
        if resp.status_code == 403:
            raise RuntimeError(
                f"当前服务账号缺少启用 {service_name} 的权限（需 Service Usage Admin 角色）。"
                f"请点击「去 GCP Console 启用」或访问：https://console.cloud.google.com/apis/library/{service_name}?project={project_id}"
            )
        raise RuntimeError(f"启用 {service_name} 失败 ({resp.status_code}): {resp.text[:400]}")
    return resp.json()


def enable_compute_api(creds: Credentials, project_id: str, timeout: float = 30.0) -> dict[str, Any]:
    """Enable compute.googleapis.com on the target GCP project."""
    return enable_project_api(creds, project_id, "compute.googleapis.com", timeout=timeout)
