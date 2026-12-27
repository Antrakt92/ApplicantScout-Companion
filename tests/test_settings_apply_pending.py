"""Settings bursts can contain both a validated WCL snapshot and later edits."""

import pytest

from applicant_scout import __main__ as main
from applicant_scout.config import read_user_config_values
from test_settings_transaction_chain import _commit, _setup, _values


@pytest.mark.parametrize("first_validated", [False, True])
@pytest.mark.parametrize("replace_pending", [False, True])
def test_pending_promotion_runs_before_only_the_latest_draft(
    monkeypatch,
    tmp_path,
    first_validated,
    replace_pending,
):
    cfg = _setup(monkeypatch, tmp_path)
    current = [cfg]
    workers, commits = [], []
    monkeypatch.setattr(main, "WCLAuth", lambda *_a, **_kw: object())

    def ready(outcome):
        commits.append(outcome.generation)
        current[0] = _commit(outcome.prepared, outcome.values).cfg

    applier = main._CoalescedSettingsApplier(
        current_cfg=lambda: current[0],
        runner=workers.append,
    )
    applier.configure(on_ready=ready)
    applier.submit(
        _values(cfg, wcl_client_id="slow"), apply_credentials=first_validated
    )
    if replace_pending:
        applier.submit(_values(cfg, wcl_client_id="older-test"), apply_credentials=True)
        applier.submit(
            _values(cfg, wcl_client_id="older-edit"), apply_credentials=False
        )
    tested = applier.submit(
        _values(
            cfg, wcl_client_id="tested", wcl_client_secret="fixture-one", region="US"
        ),
        apply_credentials=True,
    )
    applier.submit(_values(cfg, wcl_client_id="intermediate"), apply_credentials=False)
    edited = applier.submit(
        _values(
            cfg, wcl_client_id="untested", wcl_client_secret="fixture-two", region="KR"
        ),
        apply_credentials=False,
    )

    workers.pop(0)()
    assert commits == []
    assert not applier.drain(timeout_s=0)
    workers.pop(0)()
    assert commits == [tested]
    assert current[0].wcl_client_id == "tested" and current[0].region == "US"
    assert not applier.drain(timeout_s=0)
    workers.pop(0)()
    assert commits == [tested, edited]
    assert current[0].wcl_client_id == "tested" and current[0].region == "KR"
    assert current[0].wcl_client_secret == "fixture-one"
    assert current[0].draft_wcl_client_id == "untested"
    assert current[0].draft_wcl_client_secret == "fixture-two"
    saved = read_user_config_values(cfg.config_path)
    assert saved["WCL_CLIENT_ID"] == "tested"
    assert saved["WCL_CLIENT_SECRET"] == "fixture-one"
    assert saved["APSCOUT_DRAFT_WCL_CLIENT_ID"] == "untested"
    assert saved["APSCOUT_DRAFT_WCL_CLIENT_SECRET"] == "fixture-two"
    assert applier.drain(timeout_s=0) and not workers


@pytest.mark.parametrize("failure", ["promotion", "draft"])
def test_failed_pending_save_preserves_last_successful_credentials(
    monkeypatch,
    tmp_path,
    failure,
):
    cfg = _setup(monkeypatch, tmp_path)
    current = [cfg]
    workers, results = [], []
    monkeypatch.setattr(main, "WCLAuth", lambda *_a, **_kw: object())
    persist = main._persist_settings_values

    def persist_then_fail(old, values, *, apply_credentials):
        persist(old, values, apply_credentials=apply_credentials)
        if values.wcl_client_id == failure:
            raise OSError("synthetic write failure")

    def ready(outcome):
        results.append((outcome.values.wcl_client_id, outcome.ok))
        if outcome.ok:
            current[0] = _commit(outcome.prepared, outcome.values).cfg

    monkeypatch.setattr(main, "_persist_settings_values", persist_then_fail)
    applier = main._CoalescedSettingsApplier(
        current_cfg=lambda: current[0],
        runner=workers.append,
    )
    applier.configure(on_ready=ready)
    applier.submit(_values(cfg, region="US"), apply_credentials=False)
    applier.submit(_values(cfg, wcl_client_id="promotion"), apply_credentials=True)
    applier.submit(_values(cfg, wcl_client_id="draft"), apply_credentials=False)
    while workers:
        workers.pop(0)()
    assert results == [
        ("promotion", failure != "promotion"),
        ("draft", failure != "draft"),
    ]
    assert applier.drain(timeout_s=0)
    expected = cfg.wcl_client_id if failure == "promotion" else "promotion"
    assert current[0].wcl_client_id == expected
    assert read_user_config_values(cfg.config_path)["WCL_CLIENT_ID"] == expected
