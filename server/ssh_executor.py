"""Pure-Python SSH2 & SFTP execution engine (paramiko) for GCE instances."""

from __future__ import annotations

import io
import json
import logging
import os
import posixpath
import shlex
import socket
import stat
import tarfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import paramiko

from auth_manager import ensure_ssh_keypair
from gce_manager import DEFAULT_SSH_USER

logger = logging.getLogger("gcp-monitor.ssh")

MAX_OUTPUT_CHARS = 32000
MAX_UI_UPLOAD_BYTES = 20 * 1024 * 1024
SKIP_UPLOAD_DIRS = {".git", "__pycache__", "node_modules", ".venv", ".pytest_cache", ".mypy_cache"}


def truncate_text(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head - 64
    return text[:head] + f"\n... [truncated {len(text) - limit} chars] ...\n" + text[-tail:]


def _load_pkey(priv_path: Path) -> paramiko.PKey:
    return paramiko.Ed25519Key.from_private_key_file(str(priv_path))


def connect_ssh(
    host_ip: str,
    username: str = DEFAULT_SSH_USER,
    port: int = 22,
    timeout: float = 15.0,
) -> paramiko.SSHClient:
    if not host_ip:
        raise RuntimeError("实例暂无公网 IP（External NAT），无法建立 SSH 连接")
    priv_path, _ = ensure_ssh_keypair()
    pkey = _load_pkey(priv_path)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        hostname=host_ip,
        port=port,
        username=username,
        pkey=pkey,
        timeout=timeout,
        auth_timeout=timeout,
        banner_timeout=timeout,
        look_for_keys=False,
        allow_agent=False,
    )
    transport = client.get_transport()
    if transport:
        transport.set_keepalive(20)
    return client


def wait_for_ssh(
    host_ip: str,
    username: str = DEFAULT_SSH_USER,
    timeout: float = 120.0,
) -> paramiko.SSHClient:
    deadline = time.monotonic() + timeout
    last_err: Optional[Exception] = None
    while time.monotonic() < deadline:
        try:
            return connect_ssh(host_ip, username=username, timeout=10.0)
        except (
            socket.timeout,
            OSError,
            paramiko.SSHException,
            EOFError,
        ) as exc:
            last_err = exc
            time.sleep(3.0)
    raise TimeoutError(f"等待实例 {host_ip} SSH 就绪超时（>{timeout:.0f}s）: {last_err}")


def _build_env_prefix(env: Optional[dict[str, str]]) -> str:
    if not env:
        return ""
    pairs = []
    for k, v in env.items():
        clean_k = "".join(ch for ch in str(k) if ch.isalnum() or ch == "_")
        if clean_k:
            pairs.append(f"export {clean_k}={shlex.quote(str(v))}")
    return "; ".join(pairs) + "; " if pairs else ""


def run_ssh_command(
    host_ip: str,
    command: str,
    username: str = DEFAULT_SSH_USER,
    cwd: str = "",
    env: Optional[dict[str, str]] = None,
    timeout: float = 300.0,
    on_output: Optional[Callable[[str, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    """Execute a Bash command on the remote VM over SSH with streaming capture."""
    started = time.monotonic()
    client = wait_for_ssh(host_ip, username=username, timeout=min(90.0, max(30.0, timeout)))
    try:
        prefix = _build_env_prefix(env)
        if cwd.strip():
            prefix += f"mkdir -p {shlex.quote(cwd.strip())} && cd {shlex.quote(cwd.strip())} && "
        wrapped = f"bash -lc {shlex.quote(prefix + command)}"

        transport = client.get_transport()
        if transport is None:
            raise RuntimeError("SSH transport unavailable")
        chan = transport.open_session()
        chan.exec_command(wrapped)

        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []
        timed_out = False
        cancelled = False

        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                try:
                    chan.send("\x03")
                    time.sleep(0.3)
                    chan.close()
                except Exception:
                    pass
                break

            if time.monotonic() - started > timeout:
                timed_out = True
                try:
                    chan.close()
                except Exception:
                    pass
                break

            read_any = False
            while chan.recv_ready():
                data = chan.recv(8192).decode("utf-8", errors="replace")
                stdout_chunks.append(data)
                if on_output:
                    on_output(data, "")
                read_any = True

            while chan.recv_stderr_ready():
                data = chan.recv_stderr(8192).decode("utf-8", errors="replace")
                stderr_chunks.append(data)
                if on_output:
                    on_output("", data)
                read_any = True

            if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                break

            if not read_any:
                time.sleep(0.1)

        exit_code = -1
        if not timed_out and not cancelled:
            try:
                exit_code = chan.recv_exit_status()
            except Exception:
                exit_code = -1

        elapsed = round(time.monotonic() - started, 2)
        stdout = truncate_text("".join(stdout_chunks))
        stderr = truncate_text("".join(stderr_chunks))
        if timed_out:
            stderr = (stderr + f"\n[Timeout after {timeout}s]").strip()
        if cancelled:
            stderr = (stderr + "\n[Cancelled by user]").strip()

        return {
            "ok": (exit_code == 0 and not timed_out and not cancelled),
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "elapsed_seconds": elapsed,
            "timed_out": timed_out,
            "cancelled": cancelled,
        }
    finally:
        client.close()


_PROBE_SCRIPT = r"""
python3 - <<'PY'
import json, os, shutil, subprocess

def cmd_out(args):
    try:
        return subprocess.check_output(args, stderr=subprocess.DEVNULL, text=True, timeout=5).strip()
    except Exception:
        return ""

ram_total_gb = ram_used_gb = None
try:
    info = {}
    with open("/proc/meminfo") as fh:
        for line in fh:
            k, v = line.split(":", 1)
            info[k] = int(v.strip().split()[0])
    total_kb = info.get("MemTotal", 0)
    avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
    ram_total_gb = round(total_kb / 1024 / 1024, 1)
    ram_used_gb = round((total_kb - avail_kb) / 1024 / 1024, 1)
except Exception:
    pass

disk_total_gb = disk_used_gb = None
try:
    du = shutil.disk_usage("/")
    disk_total_gb = round(du.total / (1024**3), 1)
    disk_used_gb = round(du.used / (1024**3), 1)
except Exception:
    pass

gpu_name = None
vram_used_gb = vram_total_gb = gpu_util_pct = gpu_temp_c = None
nvsmi = cmd_out([
    "nvidia-smi",
    "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu",
    "--format=csv,noheader,nounits",
])
if nvsmi:
    parts = [p.strip() for p in nvsmi.splitlines()[0].split(",")]
    if len(parts) >= 5:
        gpu_name = parts[0]
        try:
            vram_used_gb = round(float(parts[1]) / 1024, 2)
            vram_total_gb = round(float(parts[2]) / 1024, 1)
            gpu_util_pct = int(float(parts[3]))
            gpu_temp_c = int(float(parts[4]))
        except Exception:
            pass

tools = {}
for name in ("python3", "uv", "blender", "ffmpeg", "docker", "nvcc", "gcc"):
    tools[name] = bool(shutil.which(name))

cpu_model = ""
try:
    with open("/proc/cpuinfo") as fh:
        for line in fh:
            if line.startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
except Exception:
    pass

print(json.dumps({
    "cpu_count": os.cpu_count(),
    "cpu_model": cpu_model,
    "ram_used_gb": ram_used_gb,
    "ram_total_gb": ram_total_gb,
    "disk_used_gb": disk_used_gb,
    "disk_total_gb": disk_total_gb,
    "gpu_name": gpu_name,
    "vram_used_gb": vram_used_gb,
    "vram_total_gb": vram_total_gb,
    "gpu_util_pct": gpu_util_pct,
    "gpu_temp_c": gpu_temp_c,
    "python_version": cmd_out(["python3", "--version"]),
    "tools": tools,
}))
PY
"""


def probe_instance_specs(host_ip: str, username: str = DEFAULT_SSH_USER) -> dict[str, Any]:
    res = run_ssh_command(host_ip, _PROBE_SCRIPT, username=username, timeout=30.0)
    if not res["ok"]:
        raise RuntimeError(f"硬件探针失败: {res['stderr'] or res['stdout']}")
    lines = [ln.strip() for ln in res["stdout"].splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.startswith("{"):
            return json.loads(ln)
    raise RuntimeError(f"无法解析硬件探针输出: {res['stdout'][:200]}")


def _expand_remote_path(sftp: paramiko.SFTPClient, remote_path: str) -> str:
    p = (remote_path or "~").strip()
    home = sftp.normalize(".")
    if p == "~":
        return home
    if p.startswith("~/"):
        return posixpath.join(home, p[2:])
    if not p.startswith("/"):
        return posixpath.join(home, p)
    return p


def _sftp_mkdir_p(sftp: paramiko.SFTPClient, remote_dir: str) -> None:
    parts = [p for p in remote_dir.split("/") if p]
    curr = "/" if remote_dir.startswith("/") else ""
    for part in parts:
        curr = posixpath.join(curr, part) if curr else part
        try:
            sftp.stat(curr)
        except IOError:
            sftp.mkdir(curr)


def list_remote_files(
    host_ip: str,
    remote_path: str = "~",
    username: str = DEFAULT_SSH_USER,
) -> dict[str, Any]:
    client = wait_for_ssh(host_ip, username=username, timeout=30.0)
    try:
        sftp = client.open_sftp()
        target = _expand_remote_path(sftp, remote_path)
        entries: list[dict[str, Any]] = []
        for attr in sftp.listdir_attr(target):
            is_dir = stat.S_ISDIR(attr.st_mode or 0)
            entries.append(
                {
                    "name": attr.filename,
                    "path": posixpath.join(target, attr.filename),
                    "type": "directory" if is_dir else "file",
                    "size": 0 if is_dir else int(attr.st_size or 0),
                    "mtime": int(attr.st_mtime or 0),
                }
            )
        entries.sort(key=lambda e: (0 if e["type"] == "directory" else 1, e["name"].lower()))
        return {"path": target, "entries": entries}
    finally:
        client.close()


def upload_to_vm(
    host_ip: str,
    local_path: str,
    remote_path: str = "",
    username: str = DEFAULT_SSH_USER,
) -> dict[str, Any]:
    src = Path(local_path).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"本地路径不存在: {src}")

    client = wait_for_ssh(host_ip, username=username, timeout=45.0)
    try:
        sftp = client.open_sftp()
        home = sftp.normalize(".")

        if src.is_file():
            dst = _expand_remote_path(sftp, remote_path) if remote_path else posixpath.join(home, src.name)
            if dst.endswith("/"):
                dst = posixpath.join(dst.rstrip("/"), src.name)
            _sftp_mkdir_p(sftp, posixpath.dirname(dst))
            sftp.put(str(src), dst)
            return {"ok": True, "kind": "file", "local_path": str(src), "remote_path": dst, "bytes": src.stat().st_size}

        # Directory upload via tar.gz stream -> extract on VM
        target_dir = _expand_remote_path(sftp, remote_path) if remote_path else posixpath.join(home, src.name)
        _sftp_mkdir_p(sftp, target_dir)
        tmp_tar = posixpath.join("/tmp", f"gcp_mon_up_{uuid.uuid4().hex[:10]}.tar.gz")

        buf = io.BytesIO()
        file_count = 0
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for root, dirs, files in os.walk(src):
                dirs[:] = [d for d in dirs if d not in SKIP_UPLOAD_DIRS]
                for fname in files:
                    fp = Path(root) / fname
                    rel = fp.relative_to(src).as_posix()
                    tf.add(fp, arcname=rel)
                    file_count += 1
        buf.seek(0)
        size_bytes = buf.getbuffer().nbytes
        sftp.putfo(buf, tmp_tar)
        sftp.close()
        client.close()

        extract_res = run_ssh_command(
            host_ip,
            f"mkdir -p {shlex.quote(target_dir)} && tar -xzf {shlex.quote(tmp_tar)} -C {shlex.quote(target_dir)} && rm -f {shlex.quote(tmp_tar)}",
            username=username,
            timeout=120.0,
        )
        if not extract_res["ok"]:
            raise RuntimeError(f"远端解压失败: {extract_res['stderr']}")
        return {
            "ok": True,
            "kind": "directory",
            "local_path": str(src),
            "remote_path": target_dir,
            "files": file_count,
            "compressed_bytes": size_bytes,
        }
    finally:
        try:
            client.close()
        except Exception:
            pass


def download_from_vm(
    host_ip: str,
    remote_path: str,
    local_path: str,
    username: str = DEFAULT_SSH_USER,
) -> dict[str, Any]:
    dst = Path(local_path).expanduser().resolve()
    client = wait_for_ssh(host_ip, username=username, timeout=45.0)
    try:
        sftp = client.open_sftp()
        rpath = _expand_remote_path(sftp, remote_path)
        st = sftp.stat(rpath)
        if not stat.S_ISDIR(st.st_mode or 0):
            if dst.exists() and dst.is_dir():
                dst = dst / posixpath.basename(rpath)
            elif str(local_path).endswith(("/", "\\")):
                dst.mkdir(parents=True, exist_ok=True)
                dst = dst / posixpath.basename(rpath)
            dst.parent.mkdir(parents=True, exist_ok=True)
            sftp.get(rpath, str(dst))
            return {"ok": True, "kind": "file", "remote_path": rpath, "local_path": str(dst), "bytes": dst.stat().st_size}

        # Directory download via remote tar.gz
        tmp_tar = posixpath.join("/tmp", f"gcp_mon_dn_{uuid.uuid4().hex[:10]}.tar.gz")
        sftp.close()
        client.close()

        pack_res = run_ssh_command(
            host_ip,
            f"tar -czf {shlex.quote(tmp_tar)} -C {shlex.quote(rpath)} .",
            username=username,
            timeout=180.0,
        )
        if not pack_res["ok"]:
            raise RuntimeError(f"远端打包目录失败: {pack_res['stderr']}")

        client2 = wait_for_ssh(host_ip, username=username, timeout=30.0)
        try:
            sftp2 = client2.open_sftp()
            buf = io.BytesIO()
            sftp2.getfo(tmp_tar, buf)
            try:
                sftp2.remove(tmp_tar)
            except Exception:
                pass
        finally:
            client2.close()

        dst.mkdir(parents=True, exist_ok=True)
        buf.seek(0)
        count = 0
        with tarfile.open(fileobj=buf, mode="r:gz") as tf:
            members = tf.getmembers()
            for m in members:
                if ".." in Path(m.name).parts:
                    continue
                tf.extract(m, path=dst)
                if m.isfile():
                    count += 1
        return {"ok": True, "kind": "directory", "remote_path": rpath, "local_path": str(dst), "files": count}
    finally:
        try:
            client.close()
        except Exception:
            pass


def delete_remote_file(
    host_ip: str, remote_path: str, username: str = DEFAULT_SSH_USER
) -> dict[str, Any]:
    client = wait_for_ssh(host_ip, username=username, timeout=30.0)
    try:
        sftp = client.open_sftp()
        rpath = _expand_remote_path(sftp, remote_path)
        st = sftp.stat(rpath)
        if stat.S_ISDIR(st.st_mode or 0):
            sftp.close()
            client.close()
            res = run_ssh_command(host_ip, f"rm -rf {shlex.quote(rpath)}", username=username, timeout=30.0)
            if not res["ok"]:
                raise RuntimeError(f"删除远端目录失败: {res['stderr']}")
        else:
            sftp.remove(rpath)
        return {"ok": True, "remote_path": rpath}
    finally:
        try:
            client.close()
        except Exception:
            pass
