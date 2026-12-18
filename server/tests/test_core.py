"""Unit tests for gcp-monitor settings, pricing, welcome credits, and GCE helpers."""

from __future__ import annotations

import json
import pathlib
from datetime import date, datetime, timedelta, timezone

import pytest

import credits
import gce_manager
import pricing
import server
import settings


@pytest.fixture()
def isolated_data_dir(tmp_path: pathlib.Path) -> pathlib.Path:
    settings.set_data_dir(tmp_path)
    return tmp_path


def test_pricing_presets_and_spot_discount() -> None:
    presets = pricing.list_presets()
    assert len(presets) >= 6
    cpu = pricing.estimate_instance_hourly_usd("n2-standard-8", spot=True, disk_gb=50, status="RUNNING")
    ondemand = pricing.estimate_instance_hourly_usd("n2-standard-8", spot=False, disk_gb=50, status="RUNNING")
    stopped = pricing.estimate_instance_hourly_usd("n2-standard-8", spot=True, disk_gb=50, status="TERMINATED")

    assert cpu["compute_hourly_usd"] < ondemand["compute_hourly_usd"]
    assert stopped["compute_hourly_usd"] == 0.0
    assert stopped["disk_hourly_usd"] > 0.0


def test_welcome_credit_summary_and_metering(isolated_data_dir: pathlib.Path) -> None:
    s = settings.ensure_account_entry("sa_test", email="sa@proj.iam.gserviceaccount.com", auth_type="service_account")
    aid = settings.get_active_account_id(s)
    assert aid == "sa_test"

    t0 = datetime(2026, 12, 18, 10, 0, 0, tzinfo=timezone.utc)
    s, delta0 = credits.meter_active_burn(aid, 0.50, now=t0)
    assert delta0 == 0.0

    t1 = t0 + timedelta(hours=2)
    s, delta1 = credits.meter_active_burn(aid, 0.0, now=t1)
    assert delta1 == pytest.approx(1.0, abs=1e-4)

    summary = credits.compute_credit_summary(s, aid, live_hourly_rate_usd=0.25, today=date(2026, 12, 18))
    assert summary["total_usd"] == 300.0
    assert summary["total_spent_usd"] == pytest.approx(1.0, abs=1e-2)
    assert summary["remaining_usd"] == pytest.approx(299.0, abs=1e-2)
    assert summary["days_until_expiry"] == 90
    assert summary["daily_budget_usd"] == pytest.approx(299.0 / 90, abs=0.05)


def test_gce_instance_parser_and_error_translation() -> None:
    raw = {
        "name": "agy-render-01",
        "id": "12345",
        "zone": "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a",
        "machineType": "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a/machineTypes/g2-standard-8",
        "status": "RUNNING",
        "networkInterfaces": [{"networkIP": "10.0.0.2", "accessConfigs": [{"natIP": "34.1.2.3"}]}],
        "scheduling": {"provisioningModel": "SPOT", "maxRunDuration": {"seconds": "10800"}},
        "guestAccelerators": [{"acceleratorType": "zones/us-central1-a/acceleratorTypes/nvidia-l4", "acceleratorCount": 1}],
        "disks": [{"boot": True, "diskSizeGb": "80"}],
        "labels": {"managed-by": "gcp-monitor"},
    }
    parsed = gce_manager._parse_instance_dict(raw)
    assert parsed["zone"] == "us-central1-a"
    assert parsed["region"] == "us-central1"
    assert parsed["nat_ip"] == "34.1.2.3"
    assert parsed["spot"] is True
    assert parsed["gpu_label"] == "1x L4"
    assert parsed["managed_by_plugin"] is True
    assert parsed["compute_hourly_usd"] > 0

    msg = gce_manager._translate_gce_error([{"code": "QUOTA_EXCEEDED", "message": "Quota 'GPUS_ALL_REGIONS' exceeded."}])
    assert "免费试用" in msg


def test_plugin_manifest_and_mcp_resource_registered(isolated_data_dir: pathlib.Path) -> None:
    manifest = json.loads((settings.PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "gcp-monitor"
    assert (settings.PLUGIN_ROOT / "mcp_config.json").is_file()
    assert (settings.PLUGIN_ROOT / "rules" / "AGENTS.md").is_file()
    assert (settings.PLUGIN_ROOT / "skills" / "gcp-monitor" / "SKILL.md").is_file()
    assert server.APP_URI == "ui://gcp-monitor/dashboard.html"


def test_large_credential_storage_and_quoted_json_path(isolated_data_dir: pathlib.Path, tmp_path: pathlib.Path) -> None:
    import auth_manager

    big_payload = json.dumps({"type": "service_account", "private_key": "A" * 3200, "client_email": "x@y.iam.gserviceaccount.com"})
    auth_manager._write_keyring("x@y.iam.gserviceaccount.com", big_payload)
    loaded = auth_manager._read_keyring("x@y.iam.gserviceaccount.com")
    assert loaded == big_payload
    auth_manager._delete_keyring("x@y.iam.gserviceaccount.com")
    assert auth_manager._read_keyring("x@y.iam.gserviceaccount.com") is None

    json_file = tmp_path / "sa key.json"
    json_file.write_text('{"type": "service_account", "client_email": "a@b"}', encoding="utf-8")
    parsed = auth_manager._read_json_input(f'"{json_file}"', "missing")
    assert parsed["client_email"] == "a@b"


def test_jpy_currency_and_bigquery_reconciliation(isolated_data_dir: pathlib.Path) -> None:
    import bigquery_sync

    assert bigquery_sync._clean_table_ref("`my-proj.billing_ds`") == ("my-proj", "billing_ds", None)
    assert bigquery_sync._clean_table_ref("my-proj.billing_ds.gcp_billing_export_v1_ABC") == (
        "my-proj",
        "billing_ds",
        "gcp_billing_export_v1_ABC",
    )

    s = settings.ensure_account_entry("sa_jp", email="jp@proj.iam.gserviceaccount.com", auth_type="service_account")
    aid = settings.get_active_account_id(s)
    assert aid == "sa_jp"

    settings.update_settings(
        lambda d: {
            **d,
            "accounts": {
                **d["accounts"],
                aid: {
                    **d["accounts"][aid],
                    "currency": "JPY",
                    "credit_total": 45000.0,
                    "bigquery_export_table": "my-proj.billing_ds",
                },
            },
        }
    )

    t0 = datetime(2026, 12, 18, 10, 0, 0, tzinfo=timezone.utc)
    credits.meter_active_burn(aid, 1.0, now=t0)  # $1/hr -> ¥150/hr
    t1 = t0 + timedelta(hours=1)
    credits.meter_active_burn(aid, 1.0, now=t1)  # +¥150 before cutoff
    t2 = t0 + timedelta(hours=3)
    credits.meter_active_burn(aid, 0.0, now=t2)  # +¥300 after cutoff

    # BigQuery reports ¥200 consumed up to t1+30m -> t1 event dropped, t2 event kept (¥300)
    updated = credits.apply_bigquery_sync(
        aid,
        {
            "resolved_table": "my-proj.billing_ds.gcp_billing_export_v1_ABC",
            "currency": "JPY",
            "promo_spent": 200.0,
            "latest_usage_time": (t1 + timedelta(minutes=30)).isoformat(),
        },
        now=t2,
    )
    summary = credits.compute_credit_summary(updated, aid, live_hourly_rate_usd=0.0, today=date(2026, 12, 18))
    assert summary["currency"] == "JPY"
    assert summary["symbol"] == "¥"
    assert summary["bq_synced_spent"] == 200
    assert summary["tracked_spent"] == 300
    assert summary["total_spent"] == 500
    assert summary["remaining"] == 44500
