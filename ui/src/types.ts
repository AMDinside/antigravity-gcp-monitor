export interface MachinePreset {
  id: string;
  label: string;
  category: "cpu" | "gpu";
  machine_type: string;
  vcpus: number;
  memory_gb: number;
  accelerator_type: string;
  accelerator_count: number;
  vram_gb: number;
  hourly_ondemand_usd: number;
  hourly_spot_usd: number;
  hourly_ondemand_local?: number;
  hourly_spot_local?: number;
  free_trial_friendly: boolean;
  default_disk_type?: string;
  quota_metric?: string;
  quota_ok?: boolean;
  spot_quota_ok?: boolean;
  quota_reason?: string;
  best_for: string;
}

export interface CurrencyMeta {
  code: string;
  symbol: string;
  name: string;
  decimals: number;
  fx_per_usd: number;
  default_credit: number;
  default_low_threshold: number;
}

export interface InstanceSpecs {
  cpu_count?: number;
  cpu_model?: string;
  ram_used_gb?: number | null;
  ram_total_gb?: number | null;
  disk_used_gb?: number | null;
  disk_total_gb?: number | null;
  gpu_name?: string | null;
  vram_used_gb?: number | null;
  vram_total_gb?: number | null;
  gpu_util_pct?: number | null;
  gpu_temp_c?: number | null;
  python_version?: string;
  tools?: Record<string, boolean>;
  probed_at?: string;
}

export interface GceInstance {
  name: string;
  id: string;
  zone: string;
  region: string;
  machine_type: string;
  accelerator_type: string;
  accelerator_count: number;
  gpu_label: string;
  hardware_label: string;
  status: string;
  spot: boolean;
  nat_ip: string;
  internal_ip: string;
  disk_gb: number;
  max_run_seconds?: number | null;
  idle_minutes?: number | null;
  compute_hourly_usd: number;
  disk_hourly_usd: number;
  total_hourly_usd: number;
  compute_hourly_local?: number;
  disk_hourly_local?: number;
  total_hourly_local?: number;
  specs?: InstanceSpecs | null;
  gcs_mount?: { bucket: string; mount_path: string; read_only?: boolean; mounted_at?: string } | null;
}

export interface CreditsSummary {
  currency: string;
  symbol: string;
  decimals: number;
  fx_per_usd: number;
  total: number;
  total_usd: number;
  manual_spent_offset: number;
  manual_spent_offset_usd: number;
  bq_synced_spent?: number;
  tracked_spent?: number;
  total_spent: number;
  total_spent_usd: number;
  remaining: number;
  remaining_usd: number;
  used_percent: number;
  expiry_date?: string | null;
  days_until_expiry?: number | null;
  expired: boolean;
  daily_budget?: number | null;
  daily_budget_usd?: number | null;
  hourly_rate_local: number;
  hourly_rate_usd: number;
  compute_hourly_usd?: number;
  compute_hourly_local?: number;
  estimated_hours_remaining?: number | null;
  running_count?: number;
  bigquery_export_table?: string;
  bq_resolved_table?: string;
  bq_last_synced_at?: string | null;
  bq_latest_usage_time?: string | null;
  bq_last_error?: string;
  has_bq_sync?: boolean;
}

export interface AccountItem {
  id: string;
  email: string;
  label?: string;
  auth_type?: string;
  project_id?: string;
  zone?: string;
  active?: boolean;
}

export interface HistoryItem {
  id: string;
  timestamp: string;
  command: string;
  instance: string;
  zone: string;
  ok: boolean;
  exit_code?: number | null;
  elapsed_seconds?: number | null;
  output_preview?: string;
}

export interface RemoteEntry {
  name: string;
  path: string;
  type: "file" | "directory";
  size: number;
  mtime: number;
}

export interface Preferences {
  poll_interval_seconds: number;
  default_zone: string;
  default_preset: string;
  default_spot: boolean;
  default_max_run_minutes: number;
  idle_alert_minutes: number;
  low_credit_threshold_usd: number;
  console_history_limit: number;
}

export interface AlertItem {
  level: "warning" | "info" | "error";
  code: string;
  message: string;
}

export interface Snapshot {
  authenticated: boolean;
  account_id?: string | null;
  email?: string | null;
  account_label?: string;
  auth_type?: string;
  error?: string | null;
  project_id: string;
  zone: string;
  projects: Array<{ project_id: string; name: string; project_number: string }>;
  api_status: {
    compute_api_enabled?: boolean | null;
    billing_api_enabled?: boolean | null;
    billing_enabled?: boolean | null;
    billing_display_name?: string;
  };
  quotas: {
    region?: string;
    gpu_quota_available?: boolean;
    gpus_all_regions_limit?: number | null;
    quotas?: Record<string, { limit: number; usage: number }>;
  };
  instances: GceInstance[];
  credits: CreditsSummary;
  currencies?: CurrencyMeta[];
  presets: MachinePreset[];
  default_zones: string[];
  preferences: Preferences;
  accounts: { active_id?: string | null; items: AccountItem[] };
  history: HistoryItem[];
  alerts: AlertItem[];
  checked_at?: string;
}
