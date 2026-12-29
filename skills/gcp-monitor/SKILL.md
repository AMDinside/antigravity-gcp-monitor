---
name: gcp-monitor
description: Standalone Google Cloud Compute Engine & Free-Trial welcome-credit controller & monitor (no gcloud CLI required). Use whenever the user wants to run rendering, simulation, Python, or shell workloads on Google Cloud, upload/download files via SFTP, provision or stop/delete Spot or On-Demand CPU/GPU VMs, check welcome-credit balance/expiry/burn rate, or open the interactive GCP Compute Monitor dashboard.
---

# GCP Compute Monitor (Standalone Direct Mode — No `gcloud` Required)

Use the `gcp-monitor` MCP server tools directly for **all** Google Cloud Compute Engine workloads (especially rendering, physics/numerical simulations, and utilizing expiring GCP welcome credits). You do **NOT** need `gcloud` CLI or manual SSH setup:
- `gcp-monitor` connects directly to the Google Cloud Compute Engine REST API, Resource Manager API, and Cloud Billing API using the user's configured Service Account JSON, OAuth2 Desktop Client, or Application Default Credentials (ADC).
- It automatically generates and manages an Ed25519 SSH keypair, injects it into VM metadata, and executes commands + transfers files over pure-Python SSH/SFTP (`paramiko`).
- Calling `run_gcp_workload`, `run_gcp_shell`, `run_gcp_python`, or `gcp_upload_file` **automatically provisions a GCE VM** if none is currently running (`auto_create=True` by default), or reuses an active `RUNNING` VM (and can automatically start a `TERMINATED` VM).

## Welcome-Credit & Cost-Control Policy (Mandatory)

- **Spot by default**: Use `spot=True` for batch rendering/simulation unless uninterrupted SLA is required. Spot stretches the 90-day welcome credits ~3x further.
- **Safety cap (`max_run_minutes`)**: New VMs default to `max_run_minutes=180` (3 hours) via GCE `maxRunDuration` so Google Cloud itself terminates/stops the VM even if the user's computer disconnects.
- **Free-Trial GPU Quota Note**: Un-upgraded GCP Free Trial projects have `GPUS_ALL_REGIONS = 0`. Call `get_gcp_status` to check quotas first; if GPU quota is `0`, prefer `cpu-compute-16` (`c2-standard-16`) or `cpu-compute-22` (`c3-standard-22`) for CPU rendering/simulation, or advise the user they can upgrade their billing account (welcome credits are still consumed first) and request GPU quota.
- **Always Stop or Delete on Completion**:
  - `stop_gcp_instance`: Stops vCPU/RAM/GPU billing (`$0.00/hr` compute) while keeping the boot disk & installed tools (Blender, CUDA packages, etc.) for instant restart.
  - `delete_gcp_instance`: Removes VM + boot disk completely (`$0.00/hr` total).
  - Always download outputs with `gcp_download_file` before deleting!

## Tools

### Monitoring & Welcome Credits
- `open_gcp_monitor`: Opens the interactive **GCP Compute Monitor** dashboard & built-in SSH console (side pane & sidebar).
- `get_gcp_status(account="", check_quotas=True)`: Returns welcome-credit balance, expiry countdown, daily recommended spend budget, live hourly burn rate (`$/hr`), project quotas (CPUs, GPUs, IPs), billing status, and active/stopped GCE VMs.
- `set_credit_config(credit_total_usd=None, expiry_date=None, manual_spent_offset_usd=None, default_zone=None, default_preset=None, default_spot=None)`: Configures welcome-credit amount (e.g. `$300`), expiry date (`YYYY-MM-DD`), already-spent offset, default zone, and default Spot setting.

### Rendering & Simulation Execution
- `run_gcp_workload(command, local_dir="", remote_dir="~/workspace", outputs_remote_path="", outputs_local_dir="", instance="", zone="", preset="cpu-render-8", spot=True, auto_create=True, auto_stop=False, auto_delete=False, setup_packages=None, timeout=1800)`: **End-to-end rendering/simulation runner** — uploads `local_dir` (if provided), optionally installs system/Python packages, runs `command`, downloads outputs to `outputs_local_dir`, and optionally stops/deletes the VM.
- `run_gcp_shell(command, instance="", zone="", preset="cpu-render-8", spot=True, auto_create=True, auto_stop=False, auto_delete=False, timeout=300, cwd="", env=None)`: Runs a Bash command on the GCE VM over SSH.
- `run_gcp_python(code="", file_path="", instance="", zone="", preset="cpu-render-8", spot=True, auto_create=True, auto_stop=False, auto_delete=False, timeout=300, env=None)`: Runs inline Python or a local `.py` script on the GCE VM.

### File Sync (SFTP) & Cloud Storage (GCS)
- `gcp_list_files(path="~", instance="", zone="")`: Lists remote directory contents with sizes.
- `gcp_upload_file(local_path, remote_path="", instance="", zone="", preset="cpu-render-8", spot=True, auto_create=True)`: Uploads a local file or entire folder (tar.gz auto-packed & extracted).
- `gcp_download_file(remote_path, local_path, instance="", zone="")`: Downloads a remote file or folder to local disk.
- `gcp_delete_file(remote_path, instance="", zone="")`: Deletes a remote file.
- `list_gcp_buckets(account="")`: Lists Cloud Storage (GCS) buckets in the active project.
- `mount_gcp_storage(bucket, mount_path="/mnt/gcs", read_only=False, instance="", zone="", account="")`: Mounts a GCS bucket onto a running GCE VM using official `gcsfuse` (auto-installed if missing).
- `unmount_gcp_storage(mount_path="/mnt/gcs", instance="", zone="", account="")`: Unmounts a `gcsfuse` mount point from the VM.

### VM Lifecycle
- `create_gcp_instance(preset="cpu-render-8", name="", zone="", machine_type="", accelerator_type="", accelerator_count=0, spot=True, disk_size_gb=50, disk_type="pd-balanced", max_run_minutes=180, auto_delete_on_max_run=False, startup_packages=None, startup_script="")`: Provisions a GCE VM, injects managed SSH key, ensures SSH firewall rule, waits until SSH is ready, and probes CPU/RAM/GPU/Disk/tools.
- `inspect_gcp_instance(instance="", zone="")`: Probes live CPU load, RAM, disk, GPU `nvidia-smi` (if present), and installed rendering/simulation tools (`blender`, `ffmpeg`, `python3`, `uv`, `docker`).
- `start_gcp_instance(instance, zone="")`: Starts a `TERMINATED` VM and waits for SSH readiness.
- `stop_gcp_instance(instance, zone="")`: Stops a `RUNNING` VM (compute billing becomes `$0.00/hr`, disk preserved).
- `delete_gcp_instance(instance, zone="")`: Permanently deletes a VM and its boot disk (`$0.00/hr` total).
- `get_gcp_console_url(instance="", zone="")`: Returns Google Cloud Console VM / Billing / Quota URLs.
