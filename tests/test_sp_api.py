"""SP-API transport, Reports, Sellers and marketplace selection - all with mocked HTTP."""

from __future__ import annotations

import datetime as dt
import gzip
import json

import pytest
import requests
from conftest import UK_ID, US_ID, make_settings, report_doc

from amazon_sales_traffic.api import sellers
from amazon_sales_traffic.api.reports import ReportsApi
from amazon_sales_traffic.api.sp_api_client import (ApiError, AuthError, QuotaExhausted,
                                                    SpApiClient)
from amazon_sales_traffic.config import marketplaces as M
from amazon_sales_traffic.services import marketplace_service


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None, content=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.content = content if content is not None else (
            json.dumps(body).encode() if body is not None else b"")
        self.text = self.content.decode("utf-8", "replace")

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i:i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def client(**kw) -> SpApiClient:
    params = dict(host="https://sellingpartnerapi-na.amazon.com", region="na",
                  refresh_token="Atzr|refresh-secret-123456", token_key="SP_API_REFRESH_TOKEN_NA",
                  client_id="cid", client_secret="client-secret-abcdef", retry_count=4)
    params.update(kw)
    return SpApiClient(**params)


def token_ok(*a, **k):
    return FakeResponse(200, {"access_token": "Atza|access-token-xyz", "expires_in": 3600})


# ── authentication ───────────────────────────────────────────────────────────
def test_access_token_is_cached_and_renewed(monkeypatch):
    c = client()
    calls = []
    monkeypatch.setattr(c.http, "post", lambda *a, **k: calls.append(1) or token_ok())
    assert c.access_token() == "Atza|access-token-xyz"
    assert c.access_token() == "Atza|access-token-xyz"
    assert len(calls) == 1
    c._token_expires = 0                         # expired
    c.access_token()
    assert len(calls) == 2


def test_lwa_refusal_is_auth_error_without_secrets(monkeypatch):
    c = client()
    monkeypatch.setattr(c.http, "post", lambda *a, **k: FakeResponse(
        400, {"error": "invalid_grant", "error_description": "bad Atzr|refresh-secret-123456"}))
    with pytest.raises(AuthError) as exc:
        c.access_token()
    assert "refresh-secret-123456" not in str(exc.value)
    assert "SP_API_REFRESH_TOKEN_NA" in str(exc.value)


# ── throttling and retries ───────────────────────────────────────────────────
def test_throttled_call_is_retried_then_succeeds(monkeypatch, no_sleep):
    c = client()
    monkeypatch.setattr(c.http, "post", token_ok)
    responses = iter([FakeResponse(429, {"errors": [{"code": "QuotaExceeded"}]},
                                   {"x-amzn-RateLimit-Limit": "0.0167"}),
                      FakeResponse(202, {"reportId": "123"})])
    monkeypatch.setattr(c.http, "request", lambda *a, **k: next(responses))
    assert c.request("POST", "/reports/2021-06-30/reports", json={}) == {"reportId": "123"}
    assert c.retries == 1
    assert no_sleep and no_sleep[0] >= 59 * 0.8         # waited ~ one token (1/0.0167 s)


def test_throttle_floor_without_rate_header(monkeypatch, no_sleep):
    """Reports operations wait ~a minute after a bare 429; Catalog only a few seconds."""
    c = client()
    monkeypatch.setattr(c.http, "post", token_ok)
    for floor, low, high in ((60.0, 60, 69), (2.0, 1.5, 2.5)):
        no_sleep.clear()
        responses = iter([FakeResponse(429, {}), FakeResponse(200, {"ok": 1})])
        monkeypatch.setattr(c.http, "request", lambda *a, **k: next(responses))
        c.request("GET", "/x", throttle_floor=floor)
        assert low <= no_sleep[0] <= high


def test_retry_after_header_is_honoured(monkeypatch, no_sleep):
    c = client()
    monkeypatch.setattr(c.http, "post", token_ok)
    responses = iter([FakeResponse(429, {}, {"Retry-After": "7"}), FakeResponse(200, {"ok": 1})])
    monkeypatch.setattr(c.http, "request", lambda *a, **k: next(responses))
    c.request("GET", "/x")
    assert no_sleep[0] == 7


def test_quota_limited_operations_keep_trying_at_a_steady_pace(monkeypatch, no_sleep):
    c = client(retry_count=3)
    monkeypatch.setattr(c.http, "post", token_ok)
    responses = iter([FakeResponse(429, {})] * 8 + [FakeResponse(202, {"reportId": "9"})])
    monkeypatch.setattr(c.http, "request", lambda *a, **k: next(responses))
    assert c.request("POST", "/reports", json={}, throttle_floor=60.0) == {"reportId": "9"}
    assert len(no_sleep) == 8 and all(60 <= w <= 69 for w in no_sleep)   # no growth to minutes


def test_quota_exhausted_after_all_attempts(monkeypatch):
    c = client(retry_count=3)
    monkeypatch.setattr(c.http, "post", token_ok)
    monkeypatch.setattr(c.http, "request",
                        lambda *a, **k: FakeResponse(429, {"errors": [{"code": "QuotaExceeded",
                                                                       "message": "x"}]}))
    with pytest.raises(QuotaExhausted):
        c.request("POST", "/reports/2021-06-30/reports", json={})
    assert c.retries == 2


def test_server_errors_and_network_errors_are_retried(monkeypatch):
    c = client()
    monkeypatch.setattr(c.http, "post", token_ok)
    seq = iter([requests.ConnectionError("reset"), FakeResponse(503, {}),
                FakeResponse(200, {"ok": True})])

    def request(*a, **k):
        item = next(seq)
        if isinstance(item, Exception):
            raise item
        return item
    monkeypatch.setattr(c.http, "request", request)
    assert c.request("GET", "/x") == {"ok": True}
    assert c.retries == 2


def test_403_renews_token_once_then_raises_auth_error(monkeypatch):
    c = client()
    tokens = []
    monkeypatch.setattr(c.http, "post", lambda *a, **k: tokens.append(1) or token_ok())
    monkeypatch.setattr(c.http, "request", lambda *a, **k: FakeResponse(
        403, {"errors": [{"code": "Unauthorized", "message": "Access denied"}]}))
    with pytest.raises(AuthError) as exc:
        c.request("GET", "/reports/2021-06-30/reports/1")
    assert len(tokens) == 2                       # initial + one forced renewal
    assert "Unauthorized" in str(exc.value)


def test_client_errors_are_not_retried(monkeypatch):
    c = client()
    monkeypatch.setattr(c.http, "post", token_ok)
    calls = []
    monkeypatch.setattr(c.http, "request", lambda *a, **k: calls.append(1) or FakeResponse(
        400, {"errors": [{"code": "InvalidInput", "message": "bad date"}]}))
    with pytest.raises(ApiError) as exc:
        c.request("POST", "/x", json={})
    assert len(calls) == 1 and exc.value.code == "InvalidInput"


# ── reports ──────────────────────────────────────────────────────────────────
def test_create_report_requests_one_day_one_marketplace(monkeypatch):
    c = client()
    seen = {}
    monkeypatch.setattr(c, "request", lambda m, p, **k: seen.update(m=m, p=p, **k)
                        or {"reportId": "987"})
    rid = ReportsApi(c).create_report(US_ID, dt.date(2026, 11, 16), "CHILD")
    assert rid == "987"
    body = seen["json"]
    assert body["reportType"] == "GET_SALES_AND_TRAFFIC_REPORT"
    assert body["marketplaceIds"] == [US_ID]
    assert body["dataStartTime"] == body["dataEndTime"] == "2026-11-16"
    assert body["reportOptions"] == {"dateGranularity": "DAY", "asinGranularity": "CHILD"}


def test_wait_polls_until_terminal_status(monkeypatch):
    c = client()
    statuses = iter(["IN_QUEUE", "IN_PROGRESS", "IN_PROGRESS", "DONE"])
    monkeypatch.setattr(c, "request", lambda m, p, **k: {"processingStatus": next(statuses),
                                                        "reportDocumentId": "doc-1"})
    seen = []
    rep = ReportsApi(c).wait("1", poll_seconds=5, timeout_minutes=5, on_status=seen.append)
    assert rep["processingStatus"] == "DONE"
    assert seen == ["IN_QUEUE", "IN_PROGRESS", "DONE"]


def test_wait_times_out(monkeypatch):
    c = client()
    monkeypatch.setattr(c, "request", lambda m, p, **k: {"processingStatus": "IN_QUEUE"})
    with pytest.raises(ApiError, match="still IN_QUEUE"):
        ReportsApi(c).wait("1", poll_seconds=5, timeout_minutes=0)


def test_download_gzip_document_parses_and_cleans_up(monkeypatch, tmp_path):
    c = client()
    payload = gzip.compress(json.dumps(report_doc(UK_ID)).encode())
    monkeypatch.setattr(c, "request", lambda m, p, **k: {
        "reportDocumentId": "d", "url": "https://s3.example/doc", "compressionAlgorithm": "GZIP"})
    monkeypatch.setattr(c.http, "get", lambda *a, **k: FakeResponse(200, content=payload))
    parsed = ReportsApi(c).download("d", work_dir=tmp_path)
    assert parsed.marketplace_ids == [UK_ID]
    assert len(parsed.sections["asin"]) == 2
    assert list(tmp_path.iterdir()) == []         # temp file removed


def test_encrypted_document_is_refused(monkeypatch):
    c = client()
    monkeypatch.setattr(c, "request", lambda m, p, **k: {
        "url": "https://s3/x", "encryptionDetails": {"standard": "AES"}})
    with pytest.raises(ApiError, match="encrypted"):
        ReportsApi(c).download("d")


# ── marketplaces ─────────────────────────────────────────────────────────────
PARTICIPATIONS = {"payload": [
    {"marketplace": {"id": US_ID, "name": "Amazon.com"},
     "participation": {"isParticipating": True, "hasSuspendedListings": False}},
    {"marketplace": {"id": "A2ZV50J4W1RKNI", "name": "Non-Amazon US"},
     "participation": {"isParticipating": True, "hasSuspendedListings": False}},
    {"marketplace": {"id": "A2EUQ1WTGCTBG2", "name": "Amazon.ca"},
     "participation": {"isParticipating": True, "hasSuspendedListings": True}},
]}


def test_participations_drop_pseudo_marketplaces(monkeypatch):
    c = client()
    monkeypatch.setattr(c, "request", lambda *a, **k: PARTICIPATIONS)
    parts = sellers.participations(c)
    assert set(parts) == {"US", "CA"}
    assert parts["CA"]["suspended_listings"] is True


def test_marketplace_resolution(monkeypatch):
    s = make_settings(region_tokens={"na": "Atzr|na-token-123456"},
                      requested_markets=("US", "CA", "MX", "JP", "UK"))
    monkeypatch.setattr(sellers, "participations", lambda c: {
        "US": {"participating": True, "suspended_listings": False},
        "CA": {"participating": True, "suspended_listings": True}})
    targets = {t.market.code: t for t in marketplace_service.resolve(s)}
    assert targets["US"].status == "ready"
    assert targets["CA"].status == "ready" and "suspended" in targets["CA"].detail
    assert targets["MX"].status == "not_authorized"          # token, but not participating
    assert targets["JP"].status == "no_token"                # FE token missing
    assert targets["UK"].status == "no_token"
    assert "SP_API_REFRESH_TOKEN_FE" in targets["JP"].detail
    assert targets["DE"].status == "not_requested"
    assert [t.market.code for t in marketplace_service.resolve(s) if t.runnable] == ["US", "CA"]


def test_unauthorised_region_does_not_block_others(monkeypatch):
    s = make_settings(requested_markets=("US", "UK"))

    def parts(c):
        if c.region == "eu":
            raise AuthError("refused", status=403)
        return {"US": {"participating": True, "suspended_listings": False}}
    monkeypatch.setattr(sellers, "participations", parts)
    targets = {t.market.code: t for t in marketplace_service.resolve(s)}
    assert targets["US"].runnable
    assert targets["UK"].status == "auth_failed" and not targets["UK"].runnable


def test_all_lists_only_accessible(monkeypatch):
    s = make_settings(region_tokens={"na": "Atzr|na-token-123456"}, requested_markets=())
    monkeypatch.setattr(sellers, "participations", lambda c: {
        "US": {"participating": True, "suspended_listings": False}})
    assert [t.market.code for t in marketplace_service.resolve(s)] == ["US"]


def test_registry_regions_and_lookup():
    assert M.lookup("GB").code == "UK"
    assert M.lookup("A1PA6795UKMFR9").code == "DE"
    assert M.BY_CODE["JP"].region == "fe" and M.BY_CODE["MX"].region == "na"
    assert M.lookup("XX") is None
