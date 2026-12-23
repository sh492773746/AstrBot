"""Cover configuration checks without a connection or production data."""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from scripts import check_wangshangliao as preflight

BOT = {"id": "test-instance", "account_id": "1", "enabled_groups": ["11", "12"]}


@pytest.fixture
def plugin_data(tmp_path, monkeypatch):
    root = tmp_path / "plugin_data"
    monkeypatch.setattr(preflight, "get_astrbot_plugin_data_path", lambda: str(root))
    path = root / "wangshangliao_moderation/settings.sqlite3"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE policies(instance,account,payload)")
        db.execute(
            "INSERT INTO policies VALUES(?,?,?)",
            ("test-instance", "1", json.dumps({"enabled_groups": ["11", "12", "13"]})),
        )
    return root


def test_integrated_group_count_uses_bound_policy_and_tenant_overrides(plugin_data):
    path = plugin_data / "wangshangliao_open/open-service.sqlite3"
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE tenants(account,group_id,present,active,paused,admission)"
        )
        db.execute("CREATE TABLE retired_groups(group_id)")
        db.execute("INSERT INTO retired_groups VALUES('13')")
        db.executemany(
            "INSERT INTO tenants VALUES(?,?,?,?,?,?)",
            [
                ("1", "11", 1, 1, 0, "verified"),
                ("1", "12", 1, 1, 1, "verified"),
                ("1", "14", 1, 1, 0, "legacy"),
                ("1", "15", 1, 1, 0, "pending"),
                ("1", "16", 0, 1, 0, "verified"),
                ("2", "17", 1, 1, 0, "verified"),
            ],
        )
    before = path.read_bytes()
    assert preflight._saved_group_count(BOT, integrated=True) == 2
    assert path.read_bytes() == before


def test_integrated_missing_tenant_store_does_not_report_zero(plugin_data):
    assert preflight._saved_group_count(BOT, integrated=True) is None
    assert not (plugin_data / "wangshangliao_open").exists()


def test_nonintegrated_count_uses_matching_policy_only(plugin_data):
    assert preflight._saved_group_count(BOT, integrated=False) == 3
    assert preflight._saved_group_count({**BOT, "account_id": "2"}, False) is None


def test_successful_offline_check_does_not_claim_a_live_connection(
    tmp_path, monkeypatch, capsys
):
    config = {"platform": [{**BOT, "type": "wangshangliao", "enable": True}]}
    (tmp_path / "cmd_config.json").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(preflight, "get_astrbot_data_path", lambda: str(tmp_path))
    monkeypatch.setattr(
        preflight, "get_astrbot_plugin_data_path", lambda: str(tmp_path)
    )
    monkeypatch.setattr(preflight.sys, "argv", ["check_wangshangliao.py"])
    monkeypatch.setattr(
        preflight.Deployment,
        "load",
        lambda: SimpleNamespace(
            message_key=SimpleNamespace(get_secret_value=lambda: "not printed")
        ),
    )
    monkeypatch.setattr(
        preflight,
        "Vault",
        lambda _: SimpleNamespace(
            load=lambda: {"business": {"uid": "1"}, "nim_token": "not printed"}
        ),
    )
    assert preflight.main() == 0
    raw = capsys.readouterr().out
    result = json.loads(raw)
    assert result["instances"] == [
        {"enabled": True, "enabled_group_count": 2, "session": "bound"}
    ]
    assert result["connection"] == "not_checked"
    assert result["live_acceptance"] == "not_performed"
    assert "not printed" not in raw
