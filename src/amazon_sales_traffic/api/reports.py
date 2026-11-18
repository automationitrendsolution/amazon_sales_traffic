"""Reports API 2021-06-30 for GET_SALES_AND_TRAFFIC_REPORT.

    createReport -> poll getReport until DONE / CANCELLED / FATAL -> getReportDocument
    -> download the pre-signed URL (GZIP) -> parse

Facts this module relies on (Amazon's report schema + measured 2026-11-18):
* one marketplace per report; the time component of dataStartTime/dataEndTime is ignored;
* `salesAndTrafficByAsin` is aggregated over the WHOLE requested range - so a per-day table
  needs one report per day (dataStartTime = dataEndTime = that day);
* a start date more than two years back gets the report CANCELLED;
* createReport and getReportDocument are limited to 1 request/minute (burst 15) per seller+app
  (`x-amzn-RateLimit-Limit: 0.0167`), getReport to 2/second;
* a one-day report is usually DONE within a minute; documents arrive GZIP-compressed and,
  in this API version, never encrypted.
"""

from __future__ import annotations

import datetime as dt
import tempfile
from pathlib import Path

from ..config.settings import REPORT_TYPE
from ..parsers import report_parser
from ..utils.retry import sleep
from .sp_api_client import ApiError, SpApiClient

BASE = "/reports/2021-06-30"
TERMINAL = ("DONE", "CANCELLED", "FATAL")


class ReportsApi:
    def __init__(self, client: SpApiClient) -> None:
        self.client = client

    def create_report(self, marketplace_id: str, day: dt.date, granularity: str) -> str:
        body = self.client.request("POST", f"{BASE}/reports", throttle_floor=60.0, json={
            "reportType": REPORT_TYPE,
            "marketplaceIds": [marketplace_id],
            "dataStartTime": day.isoformat(),
            "dataEndTime": day.isoformat(),
            "reportOptions": {"dateGranularity": "DAY", "asinGranularity": granularity},
        })
        report_id = body.get("reportId")
        if not report_id:
            raise ApiError(f"createReport returned no reportId: {body}")
        return str(report_id)

    def get_report(self, report_id: str) -> dict:
        return self.client.request("GET", f"{BASE}/reports/{report_id}", throttle_floor=1.0)

    def wait(self, report_id: str, poll_seconds: int, timeout_minutes: int,
             on_status=None) -> dict:
        """Poll until the report reaches a terminal status; returns the report record."""
        deadline = dt.datetime.now() + dt.timedelta(minutes=timeout_minutes)
        last = None
        delay = 5.0
        while True:
            report = self.get_report(report_id)
            status = report.get("processingStatus", "")
            if status != last and on_status:
                on_status(status)
            last = status
            if status in TERMINAL:
                return report
            if dt.datetime.now() >= deadline:
                raise ApiError(f"report {report_id} still {status} after {timeout_minutes} min "
                               f"(AMAZON_SALES_TRAFFIC_REPORT_TIMEOUT_MINUTES)")
            sleep(delay)
            delay = min(float(poll_seconds), delay * 1.5)

    def download(self, document_id: str, work_dir: Path | None = None) -> report_parser.ParsedReport:
        """Fetch a report document into a private temp file, parse it, delete the file."""
        doc = self.client.request("GET", f"{BASE}/documents/{document_id}",
                                  throttle_floor=60.0)
        if doc.get("encryptionDetails"):
            # Reports API 2020-09-04 encrypted documents; 2021-06-30 does not. Refuse rather
            # than store ciphertext as data.
            raise ApiError(f"report document {document_id} is encrypted - not expected from "
                           f"Reports API 2021-06-30")
        url = doc.get("url")
        if not url:
            raise ApiError(f"report document {document_id} has no download URL")
        # mkdtemp creates the directory 0700, so the downloaded sales data is private to us.
        with tempfile.TemporaryDirectory(prefix="ast-report-", dir=work_dir) as tmp:
            path = Path(tmp) / "report.json.gz"
            self.client.download(url, path)
            return report_parser.load_file(path)
