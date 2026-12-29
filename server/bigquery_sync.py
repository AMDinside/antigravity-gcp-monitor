"""Query BigQuery Cloud Billing Export tables for real promotional credit usage."""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from google.auth.credentials import Credentials

from auth_manager import format_network_error, get_authorized_session, request_with_retry

logger = logging.getLogger("gcp-monitor.bigquery")

BQ_BASE = "https://bigquery.googleapis.com/bigquery/v2"
_IDENT_RE = re.compile(r"^[a-zA-Z0-9_.-]+$")


def _clean_table_ref(raw_ref: str) -> tuple[str, str, Optional[str]]:
    """Parse `project.dataset.table` or `project.dataset` (strips backticks)."""
    cleaned = raw_ref.strip().strip("`").strip()
    if not cleaned or not _IDENT_RE.match(cleaned):
        raise ValueError(
            "BigQuery 导出表格式无效，请填写 `project_id.dataset` 或 `project_id.dataset.gcp_billing_export_v1_...`"
        )
    parts = cleaned.split(".")
    if len(parts) == 2:
        return parts[0], parts[1], None
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    raise ValueError(
        "BigQuery 导出表路径格式应为 `project_id.dataset.table` 或 `project_id.dataset`"
    )


def _discover_export_table(
    creds: Credentials, bq_project: str, dataset: str, timeout: float = 12.0, account_id: Optional[str] = None
) -> str:
    try:
        resp = request_with_retry(
            creds,
            "GET",
            f"{BQ_BASE}/projects/{bq_project}/datasets/{dataset}/tables",
            account_id=account_id,
            params={"maxResults": 50},
            timeout=timeout,
            max_retries=2,
            total_budget=15.0,
        )
    except Exception as exc:
        raise RuntimeError(f"查询 BigQuery 导出表列表失败: {format_network_error(exc)}") from exc
    if not resp.ok:
        raise RuntimeError(_format_bq_error(resp, bq_project))
    tables = resp.json().get("tables") or []
    candidates: list[str] = []
    for t in tables:
        tid = str((t.get("tableReference") or {}).get("tableId") or "")
        if tid.startswith("gcp_billing_export_v1_"):
            candidates.append(tid)
        elif tid.startswith("gcp_billing_export_resource_v1_"):
            candidates.append(tid)
    if not candidates:
        raise ValueError(
            f"在 `{bq_project}.{dataset}` 中未找到 `gcp_billing_export_v1_*` 账单导出表。"
            "若刚开启 BigQuery 导出，通常需等待数小时首次建表后才会出现。"
        )
    # Prefer standard usage export table `gcp_billing_export_v1_*`
    candidates.sort(key=lambda n: (0 if n.startswith("gcp_billing_export_v1_") else 1, n))
    return candidates[0]


def _format_bq_error(resp: Any, project_id: str) -> str:
    text = resp.text[:500]
    if resp.status_code == 403:
        if "SERVICE_DISABLED" in text or "bigquery.googleapis.com" in text:
            return (
                f"项目 {project_id} 尚未启用 BigQuery API（bigquery.googleapis.com）。"
                f"可点击启用：https://console.cloud.google.com/apis/library/bigquery.googleapis.com?project={project_id}"
            )
        return (
            f"无权访问 BigQuery（403）。请确认当前服务账号拥有 `BigQuery Data Viewer` 与 `BigQuery Job User` 角色：{text[:220]}"
        )
    if resp.status_code == 404:
        return f"未找到指定的 BigQuery 数据集或导出表（404），请确认导出表名或等待首次账单同步建表完成：{text[:220]}"
    return f"BigQuery 查询失败 ({resp.status_code}): {text[:300]}"


def fetch_promotion_credits_from_bigquery(
    creds: Credentials,
    export_ref: str,
    query_project_id: str = "",
    timeout: float = 25.0,
    account_id: Optional[str] = None,
) -> dict[str, Any]:
    """Query total PROMOTION credit consumption and gross cost from GCP Billing Export."""
    bq_proj, dataset, table = _clean_table_ref(export_ref)
    run_proj = (query_project_id or bq_proj).strip()
    sess = get_authorized_session(creds, account_id=account_id)

    if table is None:
        table = _discover_export_table(creds, bq_proj, dataset, timeout=timeout, account_id=account_id)

    fq_table = f"{bq_proj}.{dataset}.{table}"
    sql = (
        "SELECT "
        "ANY_VALUE(currency) AS currency, "
        "IFNULL(SUM((SELECT IFNULL(SUM(CAST(c.amount AS FLOAT64)), 0) "
        "FROM UNNEST(credits) c WHERE c.type = 'PROMOTION')), 0) AS promo_neg, "
        "IFNULL(SUM(CAST(cost AS FLOAT64)), 0) AS gross_cost, "
        "MAX(usage_end_time) AS latest_usage_time, "
        "COUNT(1) AS row_count "
        f"FROM `{fq_table}`"
    )

    resp = sess.post(
        f"{BQ_BASE}/projects/{run_proj}/jobs",
        json={
            "configuration": {
                "query": {
                    "query": sql,
                    "useLegacySql": False,
                }
            }
        },
        timeout=timeout,
    )
    if not resp.ok:
        raise RuntimeError(_format_bq_error(resp, run_proj))

    job = resp.json()
    job_id = ((job.get("jobReference") or {}).get("jobId")) or ""
    location = ((job.get("jobReference") or {}).get("location")) or ""

    # Wait / fetch queryResults
    params: dict[str, Any] = {"timeoutMs": 15000}
    if location:
        params["location"] = location
    try:
        res_resp = request_with_retry(
            creds,
            "GET",
            f"{BQ_BASE}/projects/{run_proj}/queries/{job_id}",
            account_id=account_id,
            params=params,
            timeout=timeout,
            max_retries=2,
            total_budget=15.0,
        )
    except Exception as exc:
        raise RuntimeError(f"获取 BigQuery 查询结果失败: {format_network_error(exc)}") from exc
    if not res_resp.ok:
        raise RuntimeError(_format_bq_error(res_resp, run_proj))

    qdata = res_resp.json()
    if not qdata.get("jobComplete", True):
        raise TimeoutError("BigQuery 查询耗时较长，请稍后重试刷新")

    rows = qdata.get("rows") or []
    if not rows:
        return {
            "resolved_table": fq_table,
            "currency": None,
            "promo_spent": 0.0,
            "gross_cost": 0.0,
            "latest_usage_time": None,
            "row_count": 0,
        }

    cells = rows[0].get("f") or []
    currency_val = cells[0].get("v") if len(cells) > 0 else None
    promo_neg = float(cells[1].get("v") or 0.0) if len(cells) > 1 else 0.0
    gross_cost = float(cells[2].get("v") or 0.0) if len(cells) > 2 else 0.0
    latest_usage_raw = cells[3].get("v") if len(cells) > 3 else None
    row_count = int(float(cells[4].get("v") or 0)) if len(cells) > 4 else 0

    latest_iso: Optional[str] = None
    if latest_usage_raw is not None:
        try:
            from datetime import datetime, timezone
            ts_float = float(latest_usage_raw)
            latest_iso = datetime.fromtimestamp(ts_float, tz=timezone.utc).isoformat()
        except (TypeError, ValueError):
            latest_iso = str(latest_usage_raw)

    return {
        "resolved_table": fq_table,
        "currency": str(currency_val).upper() if currency_val else None,
        "promo_spent": round(abs(promo_neg), 4),
        "gross_cost": round(gross_cost, 4),
        "latest_usage_time": latest_iso,
        "row_count": row_count,
    }
