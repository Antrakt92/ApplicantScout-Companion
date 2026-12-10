from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import applicant_scout.updater as updater_mod
from applicant_scout.updater import (
    DEFAULT_RELEASE_REPO,
    UpdateResult,
    check_for_update,
    download_update_installer,
    launch_update_installer,
)


class _Response:
    def __init__(self, status_code: int, body: Any):
        self.status_code = status_code
        self._body = body

    def json(self) -> Any:
        if isinstance(self._body, BaseException):
            raise self._body
        return self._body


class _Client:
    def __init__(self, response: _Response | Exception):
        self.response = response
        self.closed = False
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def get(self, *args, **kwargs) -> _Response:
        self.calls.append((args, kwargs))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    def close(self) -> None:
        self.closed = True


class _DownloadResponse:
    def __init__(
        self,
        chunks: bytes | list[bytes] = b"installer",
        *,
        headers: dict[str, str] | None = None,
        status_code: int = 200,
    ) -> None:
        self._chunks = [chunks] if isinstance(chunks, bytes) else chunks
        self.headers = headers or {}
        self.status_code = status_code
        self.closed = False

    @property
    def content(self) -> bytes:
        raise AssertionError("download responses must be streamed, not materialized")

    def __enter__(self) -> "_DownloadResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        self.closed = True

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("bad", request=None, response=None)

    def iter_bytes(self):
        yield from self._chunks


class _DownloadClient:
    def __init__(
        self, responses: dict[str, bytes | _DownloadResponse] | None = None
    ) -> None:
        self.urls: list[str] = []
        self.responses = responses or {}

    def get(self, _url: str, **_kwargs) -> _DownloadResponse:
        raise AssertionError("download installer must use client.stream()")

    def stream(self, _method: str, url: str, **_kwargs) -> _DownloadResponse:
        self.urls.append(url)
        response = self.responses.get(url, b"setup-bytes")
        if isinstance(response, _DownloadResponse):
            return response
        return _DownloadResponse(response)


def test_default_release_repo_points_to_public_companion_repo():
    assert DEFAULT_RELEASE_REPO == "Antrakt92/ApplicantScout-Companion"


def _release(
    tag: str,
    *,
    prerelease: bool = False,
    draft: bool = False,
    immutable: object = True,
    assets: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "tag_name": tag,
        "html_url": f"https://github.test/releases/tag/{tag}",
        "prerelease": prerelease,
        "draft": draft,
        "immutable": immutable,
        "assets": assets or [],
    }


def _installer_result(
    *,
    asset_url: str = "https://objects.githubusercontent.com/ApplicantScoutCompanionSetup-0.2.0.exe",
    asset_name: str = "ApplicantScoutCompanionSetup-0.2.0.exe",
    checksum_url: str = "https://objects.githubusercontent.com/setup.exe.sha256",
    checksum_name: str = "ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
) -> UpdateResult:
    return UpdateResult(
        status="available",
        message="available",
        latest_version="0.2.0",
        asset_url=asset_url,
        asset_name=asset_name,
        checksum_url=checksum_url,
        checksum_name=checksum_name,
    )


def test_update_check_prefers_installer_asset():
    client = _Client(
        _Response(
            200,
            [
                _release(
                    "v0.2.0",
                    assets=[
                        {
                            "name": "ApplicantScoutCompanion-0.2.0-portable.zip",
                            "browser_download_url": "https://objects.githubusercontent.com/portable.zip",
                        },
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe",
                            "browser_download_url": "https://objects.githubusercontent.com/setup.exe",
                        },
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
                            "browser_download_url": "https://objects.githubusercontent.com/setup.exe.sha256",
                        },
                    ],
                )
            ],
        )
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "available"
    assert result.latest_version == "v0.2.0"
    assert result.asset_name == "ApplicantScoutCompanionSetup-0.2.0.exe"
    assert result.checksum_name == "ApplicantScoutCompanionSetup-0.2.0.exe.sha256"
    assert result.checksum_url == "https://objects.githubusercontent.com/setup.exe.sha256"


def test_update_check_requests_release_immutability_api_contract():
    client = _Client(_Response(200, [_release("v0.1.0")]))

    check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert len(client.calls) == 1
    _args, kwargs = client.calls[0]
    assert kwargs["headers"] == {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ApplicantScout-Companion",
        "X-GitHub-Api-Version": "2026-03-10",
    }


@pytest.mark.parametrize("immutable", [False, None, "true", 1, 0, {}, []])
def test_update_check_rejects_false_or_malformed_release_immutability(immutable):
    client = _Client(_Response(200, [_release("v0.2.0", immutable=immutable)]))

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "unavailable"
    assert result.reason == "release_not_immutable"
    assert result.latest_version == "v0.2.0"
    assert result.asset_url is None
    assert "not immutable" in result.message


def test_update_check_rejects_missing_release_immutability():
    release = _release("v0.2.0")
    release.pop("immutable")
    client = _Client(_Response(200, [release]))

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "unavailable"
    assert result.reason == "release_not_immutable"
    assert result.latest_version == "v0.2.0"
    assert result.asset_url is None


def test_update_check_does_not_fall_back_from_newer_mutable_release():
    client = _Client(
        _Response(
            200,
            [
                _release(
                    "v0.2.0",
                    assets=[
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe",
                            "browser_download_url": "https://objects.githubusercontent.com/trusted.exe",
                        },
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
                            "browser_download_url": "https://objects.githubusercontent.com/trusted.exe.sha256",
                        },
                    ],
                ),
                _release("v0.3.0", immutable=False),
            ],
        )
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "unavailable"
    assert result.reason == "release_not_immutable"
    assert result.latest_version == "v0.3.0"
    assert result.asset_url is None


def test_update_check_does_not_select_portable_asset_for_in_app_update():
    client = _Client(
        _Response(
            200,
            [
                _release(
                    "0.2.0",
                    assets=[
                        {
                            "name": "ApplicantScoutCompanion-0.2.0-portable.zip",
                            "browser_download_url": "https://objects.githubusercontent.com/portable.zip",
                        }
                    ],
                )
            ],
        )
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "available"
    assert result.asset_name is None
    assert result.asset_url is None
    assert "no installer asset" in result.message


def test_update_check_rejects_blank_asset_download_url():
    client = _Client(
        _Response(
            200,
            [
                _release(
                    "v0.2.0",
                    assets=[
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe",
                            "browser_download_url": "   ",
                        },
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
                            "browser_download_url": "https://objects.githubusercontent.com/setup.exe.sha256",
                        },
                    ],
                )
            ],
        )
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "available"
    assert result.asset_name is None
    assert result.asset_url is None
    assert "no installer asset" in result.message


def test_update_check_ignores_assets_for_other_versions():
    client = _Client(
        _Response(
            200,
            [
                _release(
                    "v0.2.0",
                    assets=[
                        {
                            "name": "ApplicantScoutCompanionSetup-0.1.0.exe",
                            "browser_download_url": "https://objects.githubusercontent.com/stale.exe",
                        },
                        {
                            "name": "ApplicantScoutCompanion-0.1.0-portable.zip",
                            "browser_download_url": "https://objects.githubusercontent.com/stale.zip",
                        },
                    ],
                )
            ],
        )
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "available"
    assert result.latest_version == "v0.2.0"
    assert result.asset_name is None
    assert result.asset_url is None


def test_update_check_accepts_v_tag_with_unprefixed_asset_version():
    client = _Client(
        _Response(
            200,
            [
                _release(
                    "v0.2.0",
                    assets=[
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe",
                            "browser_download_url": "https://objects.githubusercontent.com/setup.exe",
                        },
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
                            "browser_download_url": "https://objects.githubusercontent.com/setup.exe.sha256",
                        },
                    ],
                )
            ],
        )
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "available"
    assert result.asset_name == "ApplicantScoutCompanionSetup-0.2.0.exe"
    assert result.checksum_name == "ApplicantScoutCompanionSetup-0.2.0.exe.sha256"


def test_update_check_reports_available_but_uninstallable_without_checksum_asset():
    client = _Client(
        _Response(
            200,
            [
                _release(
                    "v0.2.0",
                    assets=[
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe",
                            "browser_download_url": "https://objects.githubusercontent.com/setup.exe",
                        }
                    ],
                )
            ],
        )
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "blocked"
    assert result.reason == "missing_checksum"
    assert result.asset_name is None
    assert result.asset_url is None
    assert result.checksum_name is None
    assert "checksum" in result.message.lower()
    assert "blocked" in result.message.lower()
    assert updater_mod.update_result_has_installable_asset(result) is False


def test_update_check_selects_highest_stable_semver_when_releases_are_out_of_order():
    client = _Client(
        _Response(
            200,
            [
                _release("v0.1.5"),
                _release(
                    "v0.3.0",
                    assets=[
                        {
                            "name": "ApplicantScoutCompanionSetup-0.3.0.exe",
                            "browser_download_url": "https://objects.githubusercontent.com/setup-030.exe",
                        },
                        {
                            "name": "ApplicantScoutCompanionSetup-0.3.0.exe.sha256",
                            "browser_download_url": "https://objects.githubusercontent.com/setup-030.exe.sha256",
                        },
                    ],
                ),
                _release(
                    "v0.2.0",
                    assets=[
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe",
                            "browser_download_url": "https://objects.githubusercontent.com/setup-020.exe",
                        },
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
                            "browser_download_url": "https://objects.githubusercontent.com/setup-020.exe.sha256",
                        },
                    ],
                ),
            ],
        )
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "available"
    assert result.latest_version == "v0.3.0"
    assert result.asset_name == "ApplicantScoutCompanionSetup-0.3.0.exe"
    assert result.checksum_name == "ApplicantScoutCompanionSetup-0.3.0.exe.sha256"


def test_update_check_selects_asset_from_highest_release_not_first_release():
    client = _Client(
        _Response(
            200,
            [
                _release(
                    "v0.2.0",
                    assets=[
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe",
                            "browser_download_url": "https://objects.githubusercontent.com/setup-020.exe",
                        },
                        {
                            "name": "ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
                            "browser_download_url": "https://objects.githubusercontent.com/setup-020.exe.sha256",
                        },
                    ],
                ),
                _release("v0.3.0"),
            ],
        )
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "available"
    assert result.latest_version == "v0.3.0"
    assert result.asset_name is None


def test_update_check_reports_missing_installer_without_release_url():
    client = _Client(
        _Response(200, [{"tag_name": "v0.2.0", "immutable": True, "assets": []}])
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "available"
    assert result.reason is None
    assert "no installer asset" in result.message


def test_update_check_reports_up_to_date_for_same_version():
    client = _Client(_Response(200, [_release("v0.1.0")]))

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "up_to_date"


def test_update_check_ignores_prereleases_and_drafts():
    client = _Client(
        _Response(
            200,
            [
                _release("v0.3.0", prerelease=True),
                _release("v0.2.0", draft=True),
            ],
        )
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "unavailable"
    assert result.reason == "no_stable_releases"
    assert "No stable" in result.message


def test_update_check_ignores_higher_prerelease_and_draft():
    client = _Client(
        _Response(
            200,
            [
                _release("v9.0.0", prerelease=True),
                _release("v8.0.0", draft=True),
                _release("v0.2.0"),
            ],
        )
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "available"
    assert result.latest_version == "v0.2.0"


def test_update_check_skips_missing_or_unparseable_tags_when_valid_release_exists():
    client = _Client(
        _Response(
            200,
            [
                {"html_url": "https://github.test/releases/tag/missing", "assets": []},
                _release("latest"),
                _release("v0.2.0"),
            ],
        )
    )

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "available"
    assert result.latest_version == "v0.2.0"


def test_update_check_handles_github_error():
    client = _Client(_Response(403, {"message": "rate limited"}))

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "unavailable"
    assert result.reason == "http_error"
    assert "HTTP 403" in result.message


def test_update_check_handles_missing_releases_endpoint():
    client = _Client(_Response(404, {"message": "not found"}))

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "unavailable"
    assert result.reason == "not_found"
    assert "No GitHub Releases" in result.message


def test_update_check_handles_network_error():
    client = _Client(httpx.ConnectError("offline"))

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "unavailable"
    assert result.reason == "network_error"
    assert "offline" in result.message


def test_update_check_handles_owned_client_construction_error(monkeypatch):
    def fail_client(**_kwargs):
        raise httpx.ConnectError("bad proxy config")

    monkeypatch.setattr("applicant_scout.updater.httpx.Client", fail_client)

    result = check_for_update("0.1.0")

    assert result.status == "unavailable"
    assert result.reason == "client_error"
    assert "bad proxy config" in result.message


def test_update_check_handles_non_http_owned_client_construction_error(monkeypatch):
    def fail_client(**_kwargs):
        raise FileNotFoundError("missing cert bundle")

    monkeypatch.setattr("applicant_scout.updater.httpx.Client", fail_client)

    result = check_for_update("0.1.0")

    assert result.status == "unavailable"
    assert result.reason == "client_error"
    assert "missing cert bundle" in result.message


def test_update_check_closes_owned_client_on_json_error(monkeypatch):
    client = _Client(_Response(200, ValueError("not json")))

    monkeypatch.setattr(
        "applicant_scout.updater.httpx.Client", lambda **_kwargs: client
    )

    result = check_for_update("0.1.0")

    assert result.status == "unavailable"
    assert result.reason == "malformed_json"
    assert "malformed JSON" in result.message
    assert client.closed is True


def test_update_check_reports_reason_for_unexpected_response_shape():
    client = _Client(_Response(200, {"message": "not a list"}))

    result = check_for_update("0.1.0", client=client)  # type: ignore[arg-type]

    assert result.status == "unavailable"
    assert result.reason == "unexpected_response"
    assert "unexpected response" in result.message


def test_download_update_installer_saves_setup_asset_atomically(tmp_path):
    digest = hashlib.sha256(b"setup-bytes").hexdigest()
    client = _DownloadClient(
        {
            "https://objects.githubusercontent.com/setup.exe.sha256": f"{digest}  ApplicantScoutCompanionSetup-0.2.0.exe\n".encode()
        }
    )
    result = _installer_result()

    path = download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]

    assert path == tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    assert path.read_bytes() == b"setup-bytes"
    assert client.urls == [
        "https://objects.githubusercontent.com/setup.exe.sha256",
        "https://objects.githubusercontent.com/ApplicantScoutCompanionSetup-0.2.0.exe",
    ]
    assert not list(tmp_path.glob("*.tmp"))


def test_download_update_installer_prunes_aged_owned_payloads_only(
    tmp_path, monkeypatch
):
    now = 1_800_000_000.0
    monkeypatch.setattr(updater_mod.time, "time", lambda: now)
    recent_rollback = tmp_path / "ApplicantScoutCompanionSetup-0.1.9.exe"
    stale_owned = tmp_path / "ApplicantScoutCompanionSetup-0.1.8.exe"
    custom_setup = tmp_path / "ApplicantScoutCompanionSetup-custom.exe"
    noncanonical_setup = tmp_path / "ApplicantScoutCompanionSetup-01.2.3.exe"
    user_file = tmp_path / "keep-me.txt"
    setup_directory = tmp_path / "ApplicantScoutCompanionSetup-0.1.7.exe"
    for path in (
        recent_rollback,
        stale_owned,
        custom_setup,
        noncanonical_setup,
        user_file,
    ):
        path.write_bytes(path.name.encode())
    setup_directory.mkdir()
    os.utime(recent_rollback, (now, now))
    stale_time = now - updater_mod._UPDATE_INSTALLER_STALE_AGE_SECONDS - 1
    os.utime(stale_owned, (stale_time, stale_time))
    os.utime(custom_setup, (stale_time, stale_time))
    os.utime(noncanonical_setup, (stale_time, stale_time))

    result = _installer_result()
    digest = hashlib.sha256(b"setup-bytes").hexdigest()
    client = _DownloadClient(
        {
            result.checksum_url: f"{digest}  {result.asset_name}\n".encode(),
            result.asset_url: b"setup-bytes",
        }
    )

    active = download_update_installer(
        result,
        download_dir=tmp_path,
        client=client,  # type: ignore[arg-type]
    )

    assert active.read_bytes() == b"setup-bytes"
    assert recent_rollback.exists()
    assert not stale_owned.exists()
    assert custom_setup.exists()
    assert noncanonical_setup.exists()
    assert user_file.exists()
    assert setup_directory.is_dir()


def test_download_update_installer_hard_caps_recent_owned_payloads(
    tmp_path, monkeypatch
):
    now = 1_800_000_000.0
    monkeypatch.setattr(updater_mod.time, "time", lambda: now)
    retained_names = [
        "ApplicantScoutCompanionSetup-0.1.9.exe",
        "ApplicantScoutCompanionSetup-0.1.8.exe",
        "ApplicantScoutCompanionSetup-0.1.7.exe",
        "ApplicantScoutCompanionSetup-0.1.6.exe",
    ]
    for name in retained_names:
        path = tmp_path / name
        path.write_bytes(name.encode())
        os.utime(path, (now, now))

    result = _installer_result()
    digest = hashlib.sha256(b"setup-bytes").hexdigest()
    client = _DownloadClient(
        {
            result.checksum_url: f"{digest}  {result.asset_name}\n".encode(),
            result.asset_url: b"setup-bytes",
        }
    )

    active = download_update_installer(
        result,
        download_dir=tmp_path,
        client=client,  # type: ignore[arg-type]
    )

    assert active.exists()
    assert (tmp_path / retained_names[0]).exists()
    assert (tmp_path / retained_names[1]).exists()
    assert (tmp_path / retained_names[2]).exists()
    assert not (tmp_path / retained_names[3]).exists()
    assert len(list(tmp_path.glob("ApplicantScoutCompanionSetup-*.exe"))) == 4


def test_download_update_installer_cleanup_failure_is_non_fatal(tmp_path, monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(updater_mod.time, "time", lambda: now)
    rollback = tmp_path / "ApplicantScoutCompanionSetup-0.1.9.exe"
    locked_stale = tmp_path / "ApplicantScoutCompanionSetup-0.1.8.exe"
    for path in (rollback, locked_stale):
        path.write_bytes(path.name.encode())
    stale_time = now - updater_mod._UPDATE_INSTALLER_STALE_AGE_SECONDS - 1
    os.utime(locked_stale, (stale_time, stale_time))

    original_unlink = Path.unlink

    def fail_locked_unlink(path: Path, *args, **kwargs):
        if path == locked_stale:
            raise PermissionError("installer is still locked")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_locked_unlink)
    result = _installer_result()
    digest = hashlib.sha256(b"setup-bytes").hexdigest()
    client = _DownloadClient(
        {
            result.checksum_url: f"{digest}  {result.asset_name}\n".encode(),
            result.asset_url: b"setup-bytes",
        }
    )

    active = download_update_installer(
        result,
        download_dir=tmp_path,
        client=client,  # type: ignore[arg-type]
    )

    assert active.read_bytes() == b"setup-bytes"
    assert rollback.exists()
    assert locked_stale.exists()


def test_download_update_installer_accepts_case_insensitive_setup_asset(tmp_path):
    digest = hashlib.sha256(b"setup-bytes").hexdigest()
    result = UpdateResult(
        status="available",
        message="available",
        latest_version="0.2.0",
        asset_url="https://objects.githubusercontent.com/setup.exe",
        asset_name="applicantscoutcompanionsetup-0.2.0.EXE",
        checksum_url="https://objects.githubusercontent.com/setup.exe.sha256",
        checksum_name="applicantscoutcompanionsetup-0.2.0.EXE.sha256",
    )

    path = download_update_installer(
        result,
        download_dir=tmp_path,
        client=_DownloadClient(
            {"https://objects.githubusercontent.com/setup.exe.sha256": digest.encode()}
        ),
    )  # type: ignore[arg-type]

    assert path == tmp_path / "applicantscoutcompanionsetup-0.2.0.EXE"


def test_download_update_installer_requires_setup_asset(tmp_path):
    result = UpdateResult(
        status="available",
        message="available",
        latest_version="0.2.0",
        asset_url="https://objects.githubusercontent.com/portable.zip",
        asset_name="ApplicantScoutCompanion-0.2.0-portable.zip",
    )

    try:
        download_update_installer(
            result, download_dir=tmp_path, client=_DownloadClient()
        )  # type: ignore[arg-type]
    except RuntimeError as exc:
        assert "installer asset" in str(exc)
    else:
        raise AssertionError("portable asset should not be launched as an installer")


def test_download_update_installer_rejects_setup_asset_with_path_separator(tmp_path):
    result = UpdateResult(
        status="available",
        message="available",
        latest_version="v0.2.0",
        asset_url="https://objects.githubusercontent.com/setup.exe",
        asset_name=r"ApplicantScoutCompanionSetup-0.2.0.exe\evil.exe",
        checksum_url="https://objects.githubusercontent.com/setup.exe.sha256",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
    )

    try:
        download_update_installer(
            result, download_dir=tmp_path, client=_DownloadClient()
        )  # type: ignore[arg-type]
    except RuntimeError as exc:
        assert "installer asset" in str(exc)
    else:
        raise AssertionError("setup asset names must not contain path separators")


def test_download_update_installer_requires_checksum_asset(tmp_path):
    result = UpdateResult(
        status="available",
        message="available",
        latest_version="0.2.0",
        asset_url="https://objects.githubusercontent.com/setup.exe",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
    )

    try:
        download_update_installer(
            result, download_dir=tmp_path, client=_DownloadClient()
        )  # type: ignore[arg-type]
    except RuntimeError as exc:
        assert "checksum" in str(exc).lower()
    else:
        raise AssertionError("installer without checksum should not be launched")


def test_download_update_installer_rejects_blank_download_urls(tmp_path):
    result = UpdateResult(
        status="available",
        message="available",
        latest_version="v0.2.0",
        asset_url="   ",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        checksum_url="https://objects.githubusercontent.com/setup.exe.sha256",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
    )

    try:
        download_update_installer(
            result, download_dir=tmp_path, client=_DownloadClient()
        )  # type: ignore[arg-type]
    except RuntimeError as exc:
        assert "installer asset" in str(exc)
    else:
        raise AssertionError("blank installer URL should be rejected")

    result = UpdateResult(
        status="available",
        message="available",
        latest_version="v0.2.0",
        asset_url="https://objects.githubusercontent.com/setup.exe",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        checksum_url="   ",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
    )

    try:
        download_update_installer(
            result, download_dir=tmp_path, client=_DownloadClient()
        )  # type: ignore[arg-type]
    except RuntimeError as exc:
        assert "checksum" in str(exc).lower()
    else:
        raise AssertionError("blank checksum URL should be rejected")


def test_download_update_installer_rejects_malformed_checksum(tmp_path):
    result = UpdateResult(
        status="available",
        message="available",
        latest_version="0.2.0",
        asset_url="https://objects.githubusercontent.com/setup.exe",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        checksum_url="https://objects.githubusercontent.com/setup.exe.sha256",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
    )

    try:
        download_update_installer(
            result,
            download_dir=tmp_path,
            client=_DownloadClient(
                {"https://objects.githubusercontent.com/setup.exe.sha256": b"not-a-sha"}
            ),
        )  # type: ignore[arg-type]
    except RuntimeError as exc:
        assert "malformed" in str(exc).lower()
    else:
        raise AssertionError("malformed checksum should be rejected")


def test_download_update_installer_rejects_non_utf8_checksum_as_malformed(tmp_path):
    result = UpdateResult(
        status="available",
        message="available",
        latest_version="0.2.0",
        asset_url="https://objects.githubusercontent.com/setup.exe",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        checksum_url="https://objects.githubusercontent.com/setup.exe.sha256",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
    )

    try:
        download_update_installer(
            result,
            download_dir=tmp_path,
            client=_DownloadClient(
                {"https://objects.githubusercontent.com/setup.exe.sha256": b"\xff\xfe\x00"}
            ),
        )  # type: ignore[arg-type]
    except RuntimeError as exc:
        assert "malformed" in str(exc).lower()
    else:
        raise AssertionError("binary checksum should be rejected as malformed")


def test_download_update_installer_rejects_checksum_for_wrong_filename(tmp_path):
    digest = hashlib.sha256(b"setup-bytes").hexdigest()
    result = UpdateResult(
        status="available",
        message="available",
        latest_version="0.2.0",
        asset_url="https://objects.githubusercontent.com/setup.exe",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        checksum_url="https://objects.githubusercontent.com/setup.exe.sha256",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
    )

    try:
        download_update_installer(
            result,
            download_dir=tmp_path,
            client=_DownloadClient(
                {
                    "https://objects.githubusercontent.com/setup.exe.sha256": f"{digest}  Other.exe\n".encode()
                }
            ),
        )  # type: ignore[arg-type]
    except RuntimeError as exc:
        assert "filename" in str(exc).lower()
    else:
        raise AssertionError("checksum for wrong filename should be rejected")


def test_download_update_installer_rejects_hash_mismatch(tmp_path):
    wrong_digest = hashlib.sha256(b"other-bytes").hexdigest()
    result = UpdateResult(
        status="available",
        message="available",
        latest_version="0.2.0",
        asset_url="https://objects.githubusercontent.com/setup.exe",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        checksum_url="https://objects.githubusercontent.com/setup.exe.sha256",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
    )

    try:
        download_update_installer(
            result,
            download_dir=tmp_path,
            client=_DownloadClient(
                {
                    "https://objects.githubusercontent.com/setup.exe.sha256": f"{wrong_digest}  ApplicantScoutCompanionSetup-0.2.0.exe\n".encode()
                }
            ),
        )  # type: ignore[arg-type]
    except RuntimeError as exc:
        assert "checksum mismatch" in str(exc).lower()
    else:
        raise AssertionError("hash mismatch should be rejected")
    assert not (tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe").exists()


@pytest.mark.parametrize("cancelled", [False, True])
def test_locked_temporary_download_preserves_primary_outcome(tmp_path, monkeypatch, cancelled):
    class OwnedClient(_DownloadClient):
        closed = False

        def close(self):
            self.closed = True

    result = _installer_result()
    wrong_digest = hashlib.sha256(b"other-bytes").hexdigest()
    client = OwnedClient({
        result.checksum_url: f"{wrong_digest}  {result.asset_name}\n".encode(),
    })
    monkeypatch.setattr(updater_mod.httpx, "Client", lambda **_kwargs: client)
    original_unlink = Path.unlink
    blocked_cleanup = []

    def unlink(path, *args, **kwargs):
        if path.parent == tmp_path and path.suffix == ".tmp":
            blocked_cleanup.append(path)
            raise PermissionError("temporary download still open")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    def on_progress(progress):
        if cancelled and progress.phase == "verifying":
            control.cancel()

    control = updater_mod.UpdateDownloadControl(on_progress)
    error, message = (
        (updater_mod.UpdateCancelled, "Update cancelled")
        if cancelled else (RuntimeError, "checksum mismatch")
    )
    with pytest.raises(error, match=message):
        download_update_installer(result, download_dir=tmp_path, control=control)

    assert len(blocked_cleanup) == 1
    assert client.closed
    assert list(tmp_path.iterdir()) == blocked_cleanup


def test_download_update_installer_streams_installer_without_response_content(tmp_path):
    chunks = [b"setup-", b"bytes"]
    digest = hashlib.sha256(b"".join(chunks)).hexdigest()
    result = _installer_result()
    client = _DownloadClient(
        {
            "https://objects.githubusercontent.com/setup.exe.sha256": f"{digest}  {result.asset_name}\n".encode(),
            "https://objects.githubusercontent.com/ApplicantScoutCompanionSetup-0.2.0.exe": _DownloadResponse(
                chunks
            ),
        }
    )

    path = download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]

    assert path.read_bytes() == b"setup-bytes"
    assert client.urls == [
        "https://objects.githubusercontent.com/setup.exe.sha256",
        "https://objects.githubusercontent.com/ApplicantScoutCompanionSetup-0.2.0.exe",
    ]


def test_download_update_installer_rejects_oversized_checksum_before_installer_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    monkeypatch.setattr(updater_mod, "_MAX_CHECKSUM_DOWNLOAD_BYTES", 8, raising=False)
    result = _installer_result()
    client = _DownloadClient(
        {
            "https://objects.githubusercontent.com/setup.exe.sha256": _DownloadResponse(
                b"9" * 9,
                headers={"content-length": "9"},
            )
        }
    )

    with pytest.raises(RuntimeError, match="checksum.*too large"):
        download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]

    assert client.urls == ["https://objects.githubusercontent.com/setup.exe.sha256"]
    assert not (tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe").exists()


def test_download_update_installer_rejects_checksum_that_exceeds_limit_while_streaming(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    monkeypatch.setattr(updater_mod, "_MAX_CHECKSUM_DOWNLOAD_BYTES", 8, raising=False)
    result = _installer_result()
    client = _DownloadClient(
        {
            "https://objects.githubusercontent.com/setup.exe.sha256": _DownloadResponse(
                [b"1234", b"56789"],
                headers={"content-length": "8"},
            )
        }
    )

    with pytest.raises(RuntimeError, match="checksum.*too large"):
        download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]

    assert client.urls == ["https://objects.githubusercontent.com/setup.exe.sha256"]
    assert not (tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe").exists()


def test_download_update_installer_rejects_oversized_installer_content_length(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    monkeypatch.setattr(updater_mod, "_MAX_INSTALLER_DOWNLOAD_BYTES", 8, raising=False)
    digest = hashlib.sha256(b"setup-bytes").hexdigest()
    result = _installer_result()
    client = _DownloadClient(
        {
            "https://objects.githubusercontent.com/setup.exe.sha256": f"{digest}  {result.asset_name}\n".encode(),
            "https://objects.githubusercontent.com/ApplicantScoutCompanionSetup-0.2.0.exe": _DownloadResponse(
                b"setup-bytes",
                headers={"content-length": "9"},
            ),
        }
    )

    with pytest.raises(RuntimeError, match="installer.*too large"):
        download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]

    assert not (tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe").exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_download_update_installer_rejects_installer_that_exceeds_limit_while_streaming(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    monkeypatch.setattr(updater_mod, "_MAX_INSTALLER_DOWNLOAD_BYTES", 8, raising=False)
    chunks = [b"setup", b"-byt"]
    digest = hashlib.sha256(b"".join(chunks)).hexdigest()
    result = _installer_result()
    client = _DownloadClient(
        {
            "https://objects.githubusercontent.com/setup.exe.sha256": f"{digest}  {result.asset_name}\n".encode(),
            "https://objects.githubusercontent.com/ApplicantScoutCompanionSetup-0.2.0.exe": _DownloadResponse(
                [b"setup", b"-byte"],
                headers={"content-length": "8"},
            ),
        }
    )

    with pytest.raises(RuntimeError, match="installer.*too large"):
        download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]

    assert not (tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe").exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_download_update_installer_accepts_installer_at_size_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    monkeypatch.setattr(updater_mod, "_MAX_INSTALLER_DOWNLOAD_BYTES", 8, raising=False)
    content = b"12345678"
    digest = hashlib.sha256(content).hexdigest()
    result = _installer_result()
    client = _DownloadClient(
        {
            "https://objects.githubusercontent.com/setup.exe.sha256": f"{digest}  {result.asset_name}\n".encode(),
            "https://objects.githubusercontent.com/ApplicantScoutCompanionSetup-0.2.0.exe": _DownloadResponse(
                [b"1234", b"5678"],
                headers={"content-length": "8"},
            ),
        }
    )

    path = download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]

    assert path.read_bytes() == content


def _fake_registered_install(monkeypatch, tmp_path):
    """Fake a registered frozen install (exe name + unins000.exe)."""
    installed_dir = tmp_path / "Custom Apps" / "ApplicantScout Companion"
    installed_dir.mkdir(parents=True, exist_ok=True)
    (installed_dir / "unins000.exe").write_text("", encoding="utf-8")
    current_exe = str(installed_dir / "ApplicantScout.exe")
    monkeypatch.setattr("applicant_scout.updater.sys.frozen", True, raising=False)
    monkeypatch.setattr("applicant_scout.updater.sys.executable", current_exe)
    return installed_dir


def test_launch_update_installer_runs_silent_setup(monkeypatch, tmp_path):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")
    installed_dir = _fake_registered_install(monkeypatch, tmp_path)
    calls: list[list[str]] = []

    class FakePopen:
        def __init__(self, args, **_kwargs) -> None:
            calls.append(args)

    monkeypatch.setattr(
        "applicant_scout.updater.verify_update_installer_authenticity",
        lambda _path: None,
        raising=False,
    )
    monkeypatch.setattr("applicant_scout.updater.subprocess.Popen", FakePopen)

    launch_update_installer(installer)

    assert calls == [
        [
            str(installer),
            "/VERYSILENT",
            "/SUPPRESSMSGBOXES",
            "/NORESTART",
            "/APSCOUT_SELFUPDATE=1",
            f"/APSCOUT_SOURCE_PID={os.getpid()}",
            f"/APSCOUT_SOURCE_PATH={sys.executable}",
            f"/DIR={installed_dir}",
        ]
    ]


def test_launch_update_installer_returns_pollable_launch(monkeypatch, tmp_path):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")
    _fake_registered_install(monkeypatch, tmp_path)

    class FakePopen:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def poll(self) -> int:
            return 7

    monkeypatch.setattr(
        "applicant_scout.updater.verify_update_installer_authenticity",
        lambda _path: None,
        raising=False,
    )
    monkeypatch.setattr("applicant_scout.updater.subprocess.Popen", FakePopen)

    launch = launch_update_installer(installer)

    assert launch.poll() == 7


def test_launch_update_installer_preserves_frozen_install_directory(
    monkeypatch, tmp_path
):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")
    installed_dir = tmp_path / "Custom Apps" / "ApplicantScout Companion"
    installed_dir.mkdir(parents=True)
    (installed_dir / "unins000.exe").write_text("", encoding="utf-8")
    current_exe = str(installed_dir / "ApplicantScout.exe")
    calls: list[list[str]] = []

    class FakePopen:
        def __init__(self, args, **_kwargs) -> None:
            calls.append(args)

    monkeypatch.setattr("applicant_scout.updater.sys.frozen", True, raising=False)
    monkeypatch.setattr("applicant_scout.updater.sys.executable", current_exe)
    monkeypatch.setattr(
        "applicant_scout.updater.verify_update_installer_authenticity",
        lambda _path: None,
        raising=False,
    )
    monkeypatch.setattr("applicant_scout.updater.subprocess.Popen", FakePopen)

    launch_update_installer(installer)

    assert f"/DIR={os.path.dirname(current_exe)}" in calls[0]


def test_launch_update_installer_preserves_staged_frozen_install_root(
    monkeypatch, tmp_path
):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.14.2.exe"
    installer.write_text("", encoding="utf-8")
    installed_dir = tmp_path / "Custom Apps" / "ApplicantScout Companion"
    current_dir = installed_dir / "current"
    current_dir.mkdir(parents=True)
    (installed_dir / "unins000.exe").write_text("", encoding="utf-8")
    current_exe = str(current_dir / "ApplicantScout.exe")
    calls: list[list[str]] = []

    class FakePopen:
        def __init__(self, args, **_kwargs) -> None:
            calls.append(args)

    monkeypatch.setattr("applicant_scout.updater.sys.frozen", True, raising=False)
    monkeypatch.setattr("applicant_scout.updater.sys.executable", current_exe)
    monkeypatch.setattr(
        "applicant_scout.updater.verify_update_installer_authenticity",
        lambda _path: None,
        raising=False,
    )
    monkeypatch.setattr("applicant_scout.updater.subprocess.Popen", FakePopen)

    launch_update_installer(installer)

    assert f"/DIR={installed_dir}" in calls[0]


def test_launch_update_installer_does_not_install_into_portable_directory(
    monkeypatch, tmp_path
):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")
    portable_dir = tmp_path / "ApplicantScoutCompanion"
    portable_dir.mkdir()
    current_exe = str(portable_dir / "ApplicantScoutCompanion.exe")
    calls: list[list[str]] = []

    class FakePopen:
        def __init__(self, args, **_kwargs) -> None:
            calls.append(args)

    monkeypatch.setattr("applicant_scout.updater.sys.frozen", True, raising=False)
    monkeypatch.setattr("applicant_scout.updater.sys.executable", current_exe)
    monkeypatch.setattr(
        "applicant_scout.updater.verify_update_installer_authenticity",
        lambda _path: None,
        raising=False,
    )
    monkeypatch.setattr("applicant_scout.updater.subprocess.Popen", FakePopen)

    with pytest.raises(RuntimeError, match="portable ZIP manually"):
        launch_update_installer(installer)

    assert calls == []


def test_launch_update_installer_blocks_without_installer_registration(
    monkeypatch, tmp_path
):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")
    installed_dir = tmp_path / "ApplicantScout Companion"
    installed_dir.mkdir()
    current_exe = str(installed_dir / "ApplicantScout.exe")

    class FakePopen:
        def __init__(self, *_args, **_kwargs) -> None:
            raise AssertionError("blocked launch must not reach Popen")

    monkeypatch.setattr("applicant_scout.updater.sys.frozen", True, raising=False)
    monkeypatch.setattr("applicant_scout.updater.sys.executable", current_exe)
    monkeypatch.setattr(
        "applicant_scout.updater.verify_update_installer_authenticity",
        lambda _path: None,
        raising=False,
    )
    monkeypatch.setattr("applicant_scout.updater.subprocess.Popen", FakePopen)

    with pytest.raises(RuntimeError, match="portable ZIP manually"):
        launch_update_installer(installer)


def test_launch_update_installer_blocks_unfrozen_dev_run(monkeypatch, tmp_path):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")

    class FakePopen:
        def __init__(self, *_args, **_kwargs) -> None:
            raise AssertionError("blocked launch must not reach Popen")

    monkeypatch.delattr("applicant_scout.updater.sys.frozen", raising=False)
    monkeypatch.setattr(
        "applicant_scout.updater.verify_update_installer_authenticity",
        lambda _path: None,
        raising=False,
    )
    monkeypatch.setattr("applicant_scout.updater.subprocess.Popen", FakePopen)

    with pytest.raises(RuntimeError, match="running from source"):
        launch_update_installer(installer)


def test_launch_update_installer_rejects_untrusted_installer_before_popen(
    monkeypatch, tmp_path
):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")
    _fake_registered_install(monkeypatch, tmp_path)
    calls: list[list[str]] = []

    class FakePopen:
        def __init__(self, args, **_kwargs) -> None:
            calls.append(args)

    def reject(_path: Path) -> None:
        raise RuntimeError("Update installer is not trusted")

    monkeypatch.setattr(
        "applicant_scout.updater.verify_update_installer_authenticity",
        reject,
        raising=False,
    )
    monkeypatch.setattr("applicant_scout.updater.subprocess.Popen", FakePopen)

    with pytest.raises(RuntimeError, match="not trusted"):
        launch_update_installer(installer)

    assert calls == []


def test_launch_update_installer_can_skip_signature_gate_for_checksum_verified_release(
    monkeypatch, tmp_path
):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")
    _fake_registered_install(monkeypatch, tmp_path)
    verified_paths: list[Path] = []
    calls: list[list[str]] = []

    class FakePopen:
        def __init__(self, args, **_kwargs) -> None:
            calls.append(args)

    monkeypatch.setattr(
        "applicant_scout.updater.verify_update_installer_authenticity",
        lambda path: verified_paths.append(path),
        raising=False,
    )
    monkeypatch.setattr("applicant_scout.updater.subprocess.Popen", FakePopen)

    launch_update_installer(installer, require_trusted_signature=False)

    assert verified_paths == []
    assert calls and calls[0][0] == str(installer)


def test_verify_update_installer_authenticity_accepts_trusted_signed_installer(
    monkeypatch, tmp_path
):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")

    monkeypatch.setattr(
        "applicant_scout.updater._TRUSTED_SIGNER_CERT_SHA256",
        frozenset({"abc123"}),
    )
    monkeypatch.setattr(
        "applicant_scout.updater.subprocess.run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"Status":"Valid","CertSha256":"ABC123"}',
            stderr="",
        ),
    )

    updater_mod.verify_update_installer_authenticity(installer)


def test_verify_update_installer_authenticity_rejects_unpinned_valid_signature(
    monkeypatch, tmp_path
):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")

    monkeypatch.setattr(
        "applicant_scout.updater._TRUSTED_SIGNER_CERT_SHA256",
        frozenset({"different"}),
    )
    monkeypatch.setattr(
        "applicant_scout.updater.subprocess.run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"Status":"Valid","CertSha256":"ABC123"}',
            stderr="",
        ),
    )

    with pytest.raises(RuntimeError, match="not pinned"):
        updater_mod.verify_update_installer_authenticity(installer)


def test_verify_update_installer_authenticity_fails_closed_on_powershell_error(
    monkeypatch, tmp_path
):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "applicant_scout.updater.subprocess.run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="",
            stderr="Get-AuthenticodeSignature failed",
        ),
    )

    with pytest.raises(RuntimeError, match="verification failed"):
        updater_mod.verify_update_installer_authenticity(installer)


def test_verify_update_installer_authenticity_fails_closed_on_timeout(
    monkeypatch, tmp_path
):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="powershell", timeout=15)

    monkeypatch.setattr("applicant_scout.updater.subprocess.run", timeout)

    with pytest.raises(RuntimeError, match="timed out"):
        updater_mod.verify_update_installer_authenticity(installer)


def test_verify_update_installer_authenticity_fails_closed_on_malformed_json(
    monkeypatch, tmp_path
):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "applicant_scout.updater.subprocess.run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="{bad json",
            stderr="",
        ),
    )

    with pytest.raises(RuntimeError, match="malformed JSON"):
        updater_mod.verify_update_installer_authenticity(installer)


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/x/ApplicantScoutCompanionSetup-0.2.0.exe",
        "ftp://github.com/x/setup.exe",
        "https://evil.test/setup.exe",
        "https://github.com.evil.test/setup.exe",
        "https://evilgithubusercontent.com/setup.exe",
        "https://githubusercontent.com/setup.exe",
        "https://.githubusercontent.com/setup.exe",
        "not a url",
        "",
        "   ",
    ],
)
def test_update_url_allowlist_rejects_untrusted(url):
    assert updater_mod._is_allowed_update_url(url) is False


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/a/b/ApplicantScoutCompanionSetup-0.2.0.exe",
        "https://api.github.com/repos/a/b",
        "https://objects.githubusercontent.com/a/b",
        "https://release-assets.githubusercontent.com/a",
        "https://a.b.githubusercontent.com/c",
        "HTTPS://GITHUB.COM/UPPER",
        "https://github.com:443/with-port",
    ],
)
def test_update_url_allowlist_accepts_trusted(url):
    assert updater_mod._is_allowed_update_url(url) is True


def test_download_update_installer_rejects_untrusted_asset_host(tmp_path):
    result = _installer_result(asset_url="https://evil.test/setup.exe")

    with pytest.raises(RuntimeError, match="not from a trusted host"):
        download_update_installer(result, download_dir=tmp_path, client=_DownloadClient())  # type: ignore[arg-type]

    assert not (tmp_path / result.asset_name).exists()


def test_download_update_installer_rejects_untrusted_checksum_host(tmp_path):
    result = _installer_result(checksum_url="http://github.com/setup.exe.sha256")

    with pytest.raises(RuntimeError, match="not from a trusted host"):
        download_update_installer(result, download_dir=tmp_path, client=_DownloadClient())  # type: ignore[arg-type]

    assert not (tmp_path / result.asset_name).exists()


def test_download_update_installer_rejects_redirect_to_untrusted_host(tmp_path):
    result = _installer_result()
    digest = hashlib.sha256(b"setup-bytes").hexdigest()
    client = _DownloadClient(
        {
            result.checksum_url: _DownloadResponse(
                f"{digest}  {result.asset_name}\n".encode(),
                headers={"location": "https://evil.test/checksum"},
                status_code=302,
            ),
            result.asset_url: b"setup-bytes",
        }
    )

    with pytest.raises(RuntimeError, match="not from a trusted host"):
        download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]

    assert client.urls == [result.checksum_url]
    assert not (tmp_path / result.asset_name).exists()


def test_download_update_installer_follows_allowlisted_redirect(tmp_path):
    result = _installer_result()
    digest = hashlib.sha256(b"setup-bytes").hexdigest()
    final_checksum_url = (
        "https://objects.githubusercontent.com/files/real-checksum.sha256"
    )
    client = _DownloadClient(
        {
            result.checksum_url: _DownloadResponse(
                b"",
                headers={"location": "/files/real-checksum.sha256"},
                status_code=302,
            ),
            final_checksum_url: f"{digest}  {result.asset_name}\n".encode(),
        }
    )

    path = download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]

    assert path.read_bytes() == b"setup-bytes"
    assert client.urls == [
        result.checksum_url,
        final_checksum_url,
        result.asset_url,
    ]


def test_download_update_installer_rejects_redirect_loop(tmp_path):
    result = _installer_result()
    client = _DownloadClient(
        {
            result.checksum_url: _DownloadResponse(
                b"",
                headers={"location": result.checksum_url},
                status_code=302,
            ),
        }
    )

    with pytest.raises(RuntimeError, match="redirected too many times"):
        download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]


def test_download_update_installer_rejects_asset_name_for_other_version(tmp_path):
    result = _installer_result(
        asset_name="ApplicantScoutCompanionSetup-9.9.9.exe",
    )

    with pytest.raises(RuntimeError, match="installer asset"):
        download_update_installer(result, download_dir=tmp_path, client=_DownloadClient())  # type: ignore[arg-type]


def test_download_update_installer_rejects_non_versioned_setup_name(tmp_path):
    # Passes the legacy weak prefix check but not the strict version pattern.
    result = _installer_result(
        asset_name="ApplicantScoutCompanionSetup-custom.exe",
    )

    with pytest.raises(RuntimeError, match="installer asset"):
        download_update_installer(result, download_dir=tmp_path, client=_DownloadClient())  # type: ignore[arg-type]


def test_download_update_installer_rejects_checksum_with_trailing_wrong_filename(
    tmp_path,
):
    digest = hashlib.sha256(b"setup-bytes").hexdigest()
    result = _installer_result()
    client = _DownloadClient(
        {
            result.checksum_url: (
                f"{digest}  {result.asset_name}\n{digest}  Other.exe\n"
            ).encode(),
        }
    )

    with pytest.raises(RuntimeError, match="filename"):
        download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]


def test_download_update_installer_accepts_repeated_matching_checksum_lines(tmp_path):
    digest = hashlib.sha256(b"setup-bytes").hexdigest()
    result = _installer_result()
    client = _DownloadClient(
        {
            result.checksum_url: (
                f"{digest} *{result.asset_name}\n\n{digest}  {result.asset_name}\n"
            ).encode(),
        }
    )

    path = download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]

    assert path.read_bytes() == b"setup-bytes"


def test_download_update_installer_rejects_conflicting_checksum_digests(tmp_path):
    digest = hashlib.sha256(b"setup-bytes").hexdigest()
    other = hashlib.sha256(b"other-bytes").hexdigest()
    result = _installer_result()
    client = _DownloadClient(
        {
            result.checksum_url: (
                f"{digest}  {result.asset_name}\n{other}  {result.asset_name}\n"
            ).encode(),
        }
    )

    with pytest.raises(RuntimeError, match="Malformed"):
        download_update_installer(result, download_dir=tmp_path, client=client)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "current", ["dev-build", "", "0.1", "1.2.3.4", "v1.2.x", "latest"]
)
def test_update_check_rejects_unparsable_current_version(current):
    client = _Client(
        _Response(
            200,
            [
                _release(
                    "v9.9.9",
                    assets=[
                        {
                            "name": "ApplicantScoutCompanionSetup-9.9.9.exe",
                            "browser_download_url": "https://objects.githubusercontent.com/setup-999.exe",
                        },
                        {
                            "name": "ApplicantScoutCompanionSetup-9.9.9.exe.sha256",
                            "browser_download_url": "https://objects.githubusercontent.com/setup-999.exe.sha256",
                        },
                    ],
                )
            ],
        )
    )

    result = check_for_update(current, client=client)  # type: ignore[arg-type]

    assert result.status == "unavailable"
    assert result.reason == "invalid_current_version"
    assert result.asset_url is None


def test_update_check_treats_build_metadata_like_asset_selection():
    client = _Client(_Response(200, [_release("v0.2.0")]))

    result = check_for_update("0.2.0+build.5", client=client)  # type: ignore[arg-type]

    assert result.status == "up_to_date"


def test_update_check_propagates_unexpected_client_construction_error(monkeypatch):
    def fail_client(**_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("applicant_scout.updater.httpx.Client", fail_client)

    with pytest.raises(RuntimeError, match="boom"):
        check_for_update("0.1.0")


def test_semver_key_rejects_overlong_digit_runs_without_raising():
    # F4: int() raises ValueError past the string-digit limit; _semver_key
    # must map that to None instead of crashing.
    assert updater_mod._semver_key("1." + "9" * 5000 + ".0") is None
    assert updater_mod._semver_key("0.2.0") == (0, 2, 0)


def test_semver_key_rejects_non_ascii_digits():
    # F12: \d matches Unicode decimal digits; the ASCII-only pattern must not.
    assert updater_mod._semver_key("١.٢.٣") is None
    assert updater_mod._semver_key("1.٢.3") is None


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (OSError("disk gone"), "os_error"),
        (ValueError("bad shape"), "invalid_response"),
        (RecursionError("too deep"), "response_too_deep"),
    ],
)
def test_update_check_maps_fuzz_failures_to_unavailable(error, reason):
    # F5: transport/parse/depth failures must surface as unavailable with
    # distinct reasons, never propagate.
    result = check_for_update("0.1.0", client=_Client(error))  # type: ignore[arg-type]

    assert result.status == "unavailable"
    assert result.reason == reason
    assert result.asset_url is None

def test_installing_progress_message_shows_percent_when_total_known():
    assert (
        updater_mod.UpdateProgress("installing", 50, 100).message
        == "Installing update\u2026 50%"
    )
    assert (
        updater_mod.UpdateProgress("installing", 0, 100).message
        == "Installing update\u2026 0%"
    )
    assert (
        updater_mod.UpdateProgress("installing", 100, 100).message
        == "Installing update\u2026 100%"
    )


def test_installing_progress_message_keeps_legacy_text_without_total():
    assert updater_mod.UpdateProgress("installing").message == "Installing update\u2026"
    assert (
        updater_mod.UpdateProgress("installing", 5, None).message
        == "Installing update\u2026"
    )


def test_expected_install_total_anchors_on_installer_size():
    assert (
        updater_mod.expected_install_total_bytes(installer_size_bytes=100)
        == 100 * updater_mod._INSTALL_SIZE_UNCOMPRESSED_FACTOR
    )
    assert updater_mod.expected_install_total_bytes(installer_size_bytes=0) is None
    assert updater_mod.expected_install_total_bytes(installer_size_bytes=-7) is None


def test_measure_directory_bytes_sums_recursively(tmp_path):
    root = tmp_path / "staging"
    (root / "nested").mkdir(parents=True)
    (root / "a.bin").write_bytes(b"a" * 10)
    (root / "nested" / "b.bin").write_bytes(b"b" * 25)

    assert updater_mod.measure_directory_bytes(root) == 35
    assert updater_mod.measure_directory_bytes(tmp_path / "missing") == 0
    assert updater_mod.measure_directory_bytes(root / "a.bin") == 0


def test_install_progress_skips_junction_entries(tmp_path, monkeypatch):
    root = tmp_path / "stage"
    root.mkdir()
    entry = SimpleNamespace(
        path=str(root / "linked-directory"),
        is_junction=lambda: True,
        is_dir=lambda **_: True,
    )
    visited = []

    def scan(path):
        visited.append(path)
        if path != root:
            pytest.fail("installation progress left the staging tree")
        return nullcontext([entry])

    monkeypatch.setattr(updater_mod.os, "scandir", scan)
    assert updater_mod.measure_directory_bytes(root) == 0
    assert visited == [root]


def test_install_estimator_is_monotonic_and_caps_below_complete(tmp_path):
    estimator = updater_mod.InstallProgressEstimator(3000)
    seen: list[updater_mod.UpdateProgress] = []

    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "part.bin").write_bytes(b"x" * 1000)
    seen.append(estimator.observe(updater_mod.measure_directory_bytes(staging)))
    (staging / "part.bin").write_bytes(b"x" * 1500)
    seen.append(estimator.observe(updater_mod.measure_directory_bytes(staging)))
    # Promotion phase: the staging directory moves away; bytes must hold.
    for child in staging.iterdir():
        child.unlink()
    staging.rmdir()
    seen.append(estimator.observe(updater_mod.measure_directory_bytes(staging)))
    # Overshoot past the anchor (factor underestimate) must still cap at 99%.
    staging.mkdir()
    (staging / "part.bin").write_bytes(b"x" * 9000)
    seen.append(estimator.observe(updater_mod.measure_directory_bytes(staging)))

    assert [item.phase for item in seen] == ["installing"] * 4
    assert [item.downloaded_bytes for item in seen] == [1000, 1500, 1500, 2999]
    assert [item.message for item in seen] == [
        "Installing update\u2026 33%",
        "Installing update\u2026 50%",
        "Installing update\u2026 50%",
        "Installing update\u2026 99%",
    ]


def test_install_estimator_complete_reports_full_percent_only():
    estimator = updater_mod.InstallProgressEstimator(3000)

    assert estimator.observe(9000).message == "Installing update\u2026 99%"
    assert estimator.complete() == updater_mod.UpdateProgress(
        "installing", 3000, 3000
    )
    assert estimator.complete().message == "Installing update\u2026 100%"


def test_install_estimator_without_total_reports_plain_message():
    estimator = updater_mod.InstallProgressEstimator(None)

    assert estimator.observe(500).message == "Installing update\u2026"
    completed = estimator.complete()
    assert completed != updater_mod.UpdateProgress("installing")
    assert completed.message == updater_mod.format_update_install_terminal()
    assert "%" not in completed.message
    assert updater_mod.InstallProgressEstimator(None).observe(-3).downloaded_bytes == 0


def test_install_estimator_degenerate_total_reports_spinner_not_stuck_zero():
    estimator = updater_mod.InstallProgressEstimator(1)

    assert estimator.total_bytes == 1
    assert estimator.observe(0).message == "Installing update\u2026"
    progress = estimator.observe(5)
    assert progress.total_bytes is None
    assert progress.downloaded_bytes == 5
    assert "%" not in progress.message
    # Completion mirrors the spinner path: a percent-free terminal state.
    completed = estimator.complete()
    assert completed == updater_mod.UpdateProgress(
        "installing", 5, None, install_complete=True
    )
    assert completed.message == updater_mod.format_update_install_terminal()
    assert "%" not in completed.message


def test_install_estimator_unknown_total_completion_is_terminal_not_spinner():
    estimator = updater_mod.InstallProgressEstimator(None)
    estimator.observe(500)

    completed = estimator.complete()

    assert completed.install_complete is True
    assert completed.total_bytes is None
    assert completed.message != updater_mod.UpdateProgress("installing").message
    assert "100%" not in completed.message
    assert "%" not in completed.message
    # A fresh estimator still yields an explicit terminal state.
    fresh = updater_mod.InstallProgressEstimator(None).complete()
    assert fresh != updater_mod.UpdateProgress("installing")
    assert fresh.message == completed.message


def test_begin_installation_with_total_reports_percent_and_blocks_cancel():
    seen: list[updater_mod.UpdateProgress] = []
    control = updater_mod.UpdateDownloadControl(seen.append)

    control.begin_installation(total_bytes=200)

    assert seen == [updater_mod.UpdateProgress("installing", 0, 200)]
    assert seen[0].message == "Installing update\u2026 0%"
    assert control.cancel() is False


def test_install_staging_dir_resolves_dot_apscout_next(tmp_path, monkeypatch):
    monkeypatch.setattr(
        updater_mod, "_install_root_for_staging", lambda: tmp_path
    )

    assert updater_mod.install_staging_dir() == tmp_path / ".apscout-next"
    assert (
        updater_mod.install_staging_dir(tmp_path / "custom")
        == tmp_path / "custom" / ".apscout-next"
    )


def test_install_staging_dir_returns_none_without_install_root(monkeypatch):
    monkeypatch.setattr(updater_mod, "_install_root_for_staging", lambda: None)

    assert updater_mod.install_staging_dir() is None


def test_install_progress_basis_uses_downloaded_installer_size(
    tmp_path, monkeypatch
):
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_bytes(b"x" * 40)
    monkeypatch.setattr(
        updater_mod, "_install_root_for_staging", lambda: tmp_path
    )
    launch = updater_mod.InstallerLaunch(
        _process=SimpleNamespace(args=[str(installer)])
    )

    total, staging = updater_mod.install_progress_basis(launch)

    assert total == updater_mod.expected_install_total_bytes(
        installer_size_bytes=40
    )
    assert staging == tmp_path / ".apscout-next"


def test_install_progress_basis_without_installer_size_has_no_total(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        updater_mod, "_install_root_for_staging", lambda: tmp_path
    )

    total, staging = updater_mod.install_progress_basis(SimpleNamespace())

    assert total is None
    assert staging == tmp_path / ".apscout-next"


def test_installer_path_from_launch_rejects_unshaped_handles():
    assert updater_mod.installer_path_from_launch(SimpleNamespace()) is None
    assert (
        updater_mod.installer_path_from_launch(
            SimpleNamespace(_process=SimpleNamespace(args="/path/with spaces/setup.exe"))
        )
        is None
    )


def test_in_app_update_blocked_for_unfrozen_dev_run():
    reason = updater_mod.in_app_exe_update_blocked_reason(
        is_frozen=False, executable="/any/python"
    )

    assert reason is not None
    assert "running from source" in reason


def test_in_app_update_blocked_for_portable_exe_name(tmp_path):
    portable_exe = tmp_path / "ApplicantScoutCompanion.exe"
    portable_exe.write_text("", encoding="utf-8")

    reason = updater_mod.in_app_exe_update_blocked_reason(
        is_frozen=True, executable=portable_exe
    )

    assert reason is not None
    assert "portable ZIP manually" in reason


def test_in_app_update_blocked_without_installer_registration(tmp_path):
    installed_exe = tmp_path / "ApplicantScout.exe"
    installed_exe.write_text("", encoding="utf-8")

    reason = updater_mod.in_app_exe_update_blocked_reason(
        is_frozen=True, executable=installed_exe, unins000_exists=False
    )

    assert reason is not None
    assert "portable ZIP manually" in reason


def test_in_app_update_allowed_for_registered_install(tmp_path):
    installed_dir = tmp_path / "ApplicantScout Companion"
    installed_dir.mkdir()
    installed_exe = installed_dir / "ApplicantScout.exe"
    installed_exe.write_text("", encoding="utf-8")

    assert (
        updater_mod.in_app_exe_update_blocked_reason(
            is_frozen=True, executable=installed_exe, unins000_exists=True
        )
        is None
    )


def test_verify_install_promotion_confirms_matching_payload(tmp_path):
    current = tmp_path / "current"
    current.mkdir()
    (current / ".apscout-payload-version").write_text("0.2.0\n", encoding="utf-8")

    assert (
        updater_mod.verify_install_promotion(
            expected_version="0.2.0", install_root=tmp_path
        )
        is True
    )


def test_verify_install_promotion_rejects_version_mismatch(tmp_path):
    current = tmp_path / "current"
    current.mkdir()
    (current / ".apscout-payload-version").write_text("0.1.0\n", encoding="utf-8")

    assert (
        updater_mod.verify_install_promotion(
            expected_version="0.2.0", install_root=tmp_path
        )
        is False
    )


def test_verify_install_promotion_rejects_pending_marker(tmp_path):
    current = tmp_path / "current"
    current.mkdir()
    (current / ".apscout-payload-version").write_text("0.2.0", encoding="utf-8")
    (tmp_path / ".apscout-promotion-pending").write_text("upgrade", encoding="utf-8")

    assert (
        updater_mod.verify_install_promotion(
            expected_version="0.2.0", install_root=tmp_path
        )
        is False
    )


def test_verify_install_promotion_rejects_missing_marker(tmp_path):
    assert (
        updater_mod.verify_install_promotion(
            expected_version="0.2.0", install_root=tmp_path
        )
        is False
    )
    assert updater_mod.read_installed_payload_version(tmp_path) is None


def test_verify_install_promotion_is_unknown_without_expected_version(tmp_path):
    current = tmp_path / "current"
    current.mkdir()
    (current / ".apscout-payload-version").write_text("0.2.0", encoding="utf-8")

    assert (
        updater_mod.verify_install_promotion(
            expected_version=None, install_root=tmp_path
        )
        is None
    )
    assert (
        updater_mod.verify_install_promotion(
            expected_version="not-a-version", install_root=tmp_path
        )
        is None
    )


def test_verify_install_promotion_is_unknown_without_install_root(monkeypatch):
    monkeypatch.setattr(updater_mod, "_install_root_for_staging", lambda: None)

    assert (
        updater_mod.verify_install_promotion(expected_version="0.2.0") is None
    )
