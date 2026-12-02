from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import format_datetime
from threading import Barrier, Event, local

import httpx
import pytest

from applicant_scout import wcl
from test_wcl import (
    _FakeAuth,
    _character_with_empty_mplus,
    _client_for_payload,
    _wcl_payload,
)


@pytest.mark.parametrize("header, expected", [
    ("900", 900.0),
    ("0", 0.0),
    ("864000", 86400.0),
    ("9" * 5000, 300.0),
    ("-10", 300.0),
    ("1.5", 300.0),
    ("nan", 300.0),
    ("garbage", 300.0),
    (None, 300.0),
    (format_datetime(datetime.fromtimestamp(1900, timezone.utc), usegmt=True), 900.0),
    (format_datetime(datetime.fromtimestamp(900, timezone.utc), usegmt=True), 0.0),
])
def test_graphql_rate_limit_obeys_bounded_retry_after(monkeypatch, header, expected):
    monkeypatch.setattr(wcl.time, "time", lambda: 1000.0)
    monkeypatch.setattr(wcl, "monotonic", lambda: 1000.0)
    client = wcl.WCLClient(_FakeAuth(), region="EU")
    client._http.close()
    headers = {} if header is None else {"Retry-After": header}
    client._http = httpx.Client(transport=httpx.MockTransport(
        lambda _request: httpx.Response(429, headers=headers, json={})
    ))
    try:
        with pytest.raises(wcl.WCLApiError) as error:
            client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)
        assert error.value.error_kind == wcl.WCL_ERROR_RATE_LIMITED
        assert client.retry_block_remaining_seconds(now=1000.0) == expected
    finally:
        client.close()


def test_later_429_does_not_shorten_an_existing_longer_cooldown(monkeypatch):
    monkeypatch.setattr(wcl, "monotonic", lambda: 1000.0)
    client = wcl.WCLClient(_FakeAuth(), region="EU")
    try:
        client._set_retry_block_if_current(0, wcl.WCL_ERROR_RATE_LIMITED, retry_seconds=900.0)
        client._set_retry_block_if_current(0, wcl.WCL_ERROR_RATE_LIMITED, retry_seconds=300.0)
        assert client.retry_block_remaining_seconds(now=1000.0) == 900.0
        client.reconfigure_auth(_FakeAuth())
        client._set_retry_block_if_current(0, wcl.WCL_ERROR_RATE_LIMITED, retry_seconds=900.0)
        assert client.retry_block_remaining_seconds(now=1000.0) == 0.0
    finally:
        client.close()


def test_retry_and_quota_remaining_ignore_wall_clock_corrections(monkeypatch):
    wall_clock = [1_000.0]
    elapsed_clock = [10.0]
    monkeypatch.setattr(wcl.time, "time", lambda: wall_clock[0])
    monkeypatch.setattr(wcl, "monotonic", lambda: elapsed_clock[0])
    client = wcl.WCLClient(_FakeAuth(), region="EU")
    try:
        client._set_retry_block_if_current(0, wcl.WCL_ERROR_RATE_LIMITED, retry_seconds=30.0)
        client._record_quota_snapshot(wcl.RateLimitInfo(100.0, 20.0, 60.0))
        elapsed_clock[0] += 5.0
        for wall_time in (5_000.0, 500.0):
            wall_clock[0] = wall_time
            assert client.retry_block_remaining_seconds() == 25.0
            assert client.quota_reset_remaining_seconds() == 55.0
            assert (
                client.fetch_character_ranks("Scout", "ravencrest", spec_id=71).error_kind
                == wcl.WCL_ERROR_RATE_LIMITED
            )
            with pytest.raises(wcl.WCLApiError, match="retrying in 25s"):
                client.fetch_character_raid_boss_details("Scout", "ravencrest", spec_id=71)
        elapsed_clock[0] += 55.0
        assert client.retry_block_remaining_seconds() == 0.0
        assert client.quota_reset_remaining_seconds() == 0.0
    finally:
        client.close()


def test_oauth_rate_limit_sets_cooldown_from_retry_after(monkeypatch, tmp_path):
    monkeypatch.setattr(wcl, "monotonic", lambda: 10.0)
    client = wcl.WCLClient(wcl.WCLAuth("client", "secret", tmp_path))
    called = []

    def respond(request):
        called.append(request)
        assert str(request.url) == wcl.WCL_OAUTH_URL
        return httpx.Response(429, headers={"Retry-After": "900"}, json={})

    oauth_http = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(wcl.httpx, "Client", lambda **_kwargs: oauth_http)
    try:
        with pytest.raises(wcl.WCLAuthError, match="HTTP 429"):
            client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)
        assert client.retry_block_remaining_seconds() == 900.0
        assert (
            client.fetch_character_ranks("Scout", "ravencrest", spec_id=71).error_kind
            == wcl.WCL_ERROR_RATE_LIMITED
        )
        assert len(called) == 1
    finally:
        client.close()


def test_parallel_oauth_waiter_respects_retry_after(monkeypatch, tmp_path):
    monkeypatch.setattr(wcl, "monotonic", lambda: 10.0)
    client = wcl.WCLClient(wcl.WCLAuth("client", "secret", tmp_path))
    initial_checks = Barrier(2)
    caller = local()
    active_retry_block = client._active_wcl_retry_block

    def synchronize_entry(now):
        block = active_retry_block(now)
        if not getattr(caller, "checked", False):
            caller.checked = True
            initial_checks.wait(timeout=5)
        return block

    monkeypatch.setattr(client, "_active_wcl_retry_block", synchronize_entry)
    http_client = httpx.Client
    requested = []

    def respond(request):
        requested.append(request.url)
        assert str(request.url) == wcl.WCL_OAUTH_URL
        return httpx.Response(429, headers={"Retry-After": "900"}, json={})

    transport = httpx.MockTransport(respond)
    client._http.close()
    client._http = http_client(transport=transport)
    monkeypatch.setattr(wcl.httpx, "Client", lambda **kwargs: http_client(transport=transport, **kwargs))

    def fetch():
        try:
            return client.fetch_character_ranks("Scout", "ravencrest", spec_id=71).error_kind
        except (wcl.WCLAuthError, wcl.WCLApiError) as error:
            return error.error_kind

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(fetch) for _ in range(2)]
            assert [outcome.result(timeout=5) for outcome in outcomes] == [
                wcl.WCL_ERROR_RATE_LIMITED, wcl.WCL_ERROR_RATE_LIMITED,
            ]
        assert len(requested) == 1
        assert client.retry_block_remaining_seconds() == 900.0
    finally:
        client.close()


def test_startup_oauth_probe_shares_retry_after_with_waiting_fetch(monkeypatch, tmp_path):
    monkeypatch.setattr(wcl, "monotonic", lambda: 10.0)
    auth = wcl.WCLAuth("client", "secret", tmp_path)
    client = wcl.WCLClient(auth)
    validation = client.begin_auth_validation()
    assert validation is not None
    probe_entered, fetch_entered, release_probe = Event(), Event(), Event()
    requested = []
    caller = local()
    http_client = httpx.Client
    original_retry_block = client._active_wcl_retry_block

    def respond(request):
        requested.append(request.url)
        assert str(request.url) == wcl.WCL_OAUTH_URL
        if len(requested) == 1:
            probe_entered.set()
            assert release_probe.wait(timeout=5)
        return httpx.Response(429, headers={"Retry-After": "900"}, json={})

    transport = httpx.MockTransport(respond)
    client._http.close()
    client._http = http_client(transport=transport)
    monkeypatch.setattr(wcl.httpx, "Client", lambda **kwargs: http_client(transport=transport, **kwargs))

    def notify_fetch_entry(now):
        block = original_retry_block(now)
        if getattr(caller, "active", False):
            fetch_entered.set()
        return block

    monkeypatch.setattr(client, "_active_wcl_retry_block", notify_fetch_entry)

    def fetch():
        caller.active = True
        try:
            return client.fetch_character_ranks("Scout", "ravencrest", spec_id=71).error_kind
        except (wcl.WCLAuthError, wcl.WCLApiError) as error:
            return error.error_kind

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            probe = pool.submit(client.run_auth_validation, validation)
            try:
                assert probe_entered.wait(timeout=5)
                waiter = pool.submit(fetch)
                assert fetch_entered.wait(timeout=5)
            finally:
                release_probe.set()
            probe.result(timeout=5)
            assert waiter.result(timeout=5) == wcl.WCL_ERROR_RATE_LIMITED
        assert len(requested) == 1
        assert client.connection_status.error_kind == wcl.WCL_ERROR_RATE_LIMITED
        assert client.retry_block_remaining_seconds() == 900.0
        next_validation = client.begin_auth_validation()
        assert next_validation is not None
        client.run_auth_validation(next_validation)
        assert len(requested) == 1
        assert client.connection_status.error_kind == wcl.WCL_ERROR_RATE_LIMITED
    finally:
        client.close()


@pytest.mark.parametrize("retire", ["reconfigure", "revision", "close"])
def test_retired_startup_oauth_probe_cannot_set_retry_block(monkeypatch, tmp_path, retire):
    auth = wcl.WCLAuth("client", "secret", tmp_path)
    client = wcl.WCLClient(auth)

    def probe():
        if retire == "reconfigure":
            client.reconfigure_auth(_FakeAuth(), validated=True)
        elif retire == "close":
            client.close()
        else:
            client.mark_active_auth_validated()
        raise wcl.WCLAuthError(
            "OAuth failed (HTTP 429)",
            error_kind=wcl.WCL_ERROR_RATE_LIMITED,
            retry_seconds=900.0,
        )

    monkeypatch.setattr(auth, "probe_online", probe)
    try:
        validation = client.begin_auth_validation()
        assert validation is not None
        client.run_auth_validation(validation)
        expected_status = "unknown" if retire == "close" else "oauth_ready"
        assert client.connection_status.state == expected_status
        assert client.retry_block_remaining_seconds() == 0.0
    finally:
        client.close()


def test_cached_token_allows_fetch_during_startup_oauth_probe(monkeypatch, tmp_path):
    auth = wcl.WCLAuth("client", "secret", tmp_path)
    auth._token = wcl._Token("cached-token", wcl.time.time() + 3600, auth._client_fingerprint)
    client = wcl.WCLClient(auth)
    entered, release = Event(), Event()

    def request_token():
        entered.set()
        assert release.wait(timeout=5)
        return wcl._Token("fresh-token", wcl.time.time() + 3600, auth._client_fingerprint)

    monkeypatch.setattr(auth, "_request_token", request_token)

    def graphql(request):
        assert str(request.url) == wcl.WCL_API_URL
        assert request.headers["Authorization"] == "Bearer cached-token"
        return httpx.Response(200, json=_wcl_payload(_character_with_empty_mplus()))

    client._http.close()
    client._http = httpx.Client(transport=httpx.MockTransport(graphql))
    try:
        validation = client.begin_auth_validation()
        assert validation is not None
        with ThreadPoolExecutor(max_workers=2) as pool:
            probe = pool.submit(client.run_auth_validation, validation)
            try:
                assert entered.wait(timeout=5)
                waiter = pool.submit(client.fetch_character_ranks, "Scout", "ravencrest", 71)
                assert waiter.result(timeout=2).error == ""
                assert not probe.done()
            finally:
                release.set()
            probe.result(timeout=5)
    finally:
        client.close()


def test_retired_oauth_does_not_block_fetch_using_new_credentials(monkeypatch):
    client, http = _client_for_payload(_wcl_payload(_character_with_empty_mplus()))
    entered, release = Event(), Event()

    def old_oauth():
        entered.set()
        assert release.wait(timeout=5)
        raise wcl.WCLAuthError(
            "OAuth failed (HTTP 429)",
            error_kind=wcl.WCL_ERROR_RATE_LIMITED,
            retry_seconds=900.0,
        )

    monkeypatch.setattr(client._auth, "get_token", old_oauth)

    def fetch():
        return client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            old_request = pool.submit(fetch)
            try:
                assert entered.wait(timeout=5)
                client.reconfigure_auth(_FakeAuth())
                fresh_request = pool.submit(fetch)
                assert fresh_request.result(timeout=3).error == ""
                assert len(http.calls) == 1
            finally:
                release.set()
            with pytest.raises(wcl.WCLAuthError, match="HTTP 429"):
                old_request.result(timeout=5)
        assert client.retry_block_remaining_seconds() == 0.0
    finally:
        client.close()
