"""设备保活服务测试：间隔配置容错、启停门控、并发忙响应与状态持久化。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.core import config as config_module
from backend.services import device_keepalive as dk_mod
from backend.services.device_keepalive import DeviceKeepaliveService


def _fake_cfg(settings: dict) -> SimpleNamespace:
    return SimpleNamespace(get_global_settings=lambda: dict(settings))


@pytest.fixture()
def keepalive(tmp_path, monkeypatch):
    """隔离数据目录的服务实例 + 可控配置与 telegram 替身。"""

    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
    config_module.get_settings.cache_clear()

    settings = {"device_keepalive_enabled": True}
    monkeypatch.setattr(dk_mod, "get_config_service", lambda: _fake_cfg(settings))
    tg = MagicMock()
    tg.list_accounts.return_value = [{"name": "acc1"}]
    tg.check_account_status = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(dk_mod, "get_telegram_service", lambda: tg)

    svc = DeviceKeepaliveService()
    yield SimpleNamespace(svc=svc, settings=settings, tg=tg)
    config_module.get_settings.cache_clear()


class TestIntervalParsing:
    @pytest.mark.asyncio()
    async def test_invalid_interval_falls_back_to_default(self, keepalive):
        keepalive.settings["device_keepalive_interval_days"] = "abc"
        result = await keepalive.svc.run_due()
        assert result["interval_days"] == 30
        assert result["kept_alive"] == 1

    @pytest.mark.asyncio()
    @pytest.mark.parametrize(
        ("value", "expected"),
        [(0, 1), (-5, 1), (999, 170), ("7", 7), (30, 30)],
    )
    async def test_interval_clamped_to_bounds(self, keepalive, value, expected):
        keepalive.settings["device_keepalive_interval_days"] = value
        result = await keepalive.svc.run_due()
        assert result["interval_days"] == expected


class TestEnabledGate:
    @pytest.mark.asyncio()
    async def test_disabled_without_force_short_circuits(self, keepalive):
        keepalive.settings["device_keepalive_enabled"] = False
        result = await keepalive.svc.run_due()
        assert result["enabled"] is False
        assert result["checked"] == 0
        keepalive.tg.check_account_status.assert_not_awaited()

    @pytest.mark.asyncio()
    async def test_disabled_with_force_still_runs(self, keepalive):
        keepalive.settings["device_keepalive_enabled"] = False
        result = await keepalive.svc.run_due(force=True)
        assert result["enabled"] is False
        assert result["kept_alive"] == 1

    @pytest.mark.asyncio()
    async def test_busy_response_reports_real_enabled(self, keepalive):
        keepalive.settings["device_keepalive_enabled"] = False
        await keepalive.svc._running_lock.acquire()
        try:
            result = await keepalive.svc.run_due()
        finally:
            keepalive.svc._running_lock.release()
        assert result["success"] is False
        assert result["enabled"] is False
        assert "运行中" in result["message"]


class TestAccountSpacing:
    @pytest.mark.asyncio()
    async def test_delay_between_checked_accounts(self, keepalive, monkeypatch):
        keepalive.tg.list_accounts.return_value = [
            {"name": "acc1"},
            {"name": "acc2"},
            {"name": "acc3"},
        ]
        delays: list[float] = []

        async def capture(delay: float) -> None:
            delays.append(delay)

        monkeypatch.setattr(keepalive.svc, "_sleep_between_accounts", capture)
        result = await keepalive.svc.run_due()
        assert result["kept_alive"] == 3
        # 3 个号之间隔两次，第一个号前面不隔
        assert len(delays) == 2
        assert all(30.0 <= d <= 120.0 for d in delays)

    @pytest.mark.asyncio()
    async def test_force_uses_short_delay(self, keepalive, monkeypatch):
        keepalive.tg.list_accounts.return_value = [
            {"name": "acc1"},
            {"name": "acc2"},
        ]
        delays: list[float] = []

        async def capture(delay: float) -> None:
            delays.append(delay)

        monkeypatch.setattr(keepalive.svc, "_sleep_between_accounts", capture)
        result = await keepalive.svc.run_due(force=True)
        assert result["kept_alive"] == 2
        assert len(delays) == 1
        assert all(3.0 <= d <= 10.0 for d in delays)

    @pytest.mark.asyncio()
    async def test_skipped_accounts_do_not_trigger_delay(self, keepalive, monkeypatch):
        keepalive.tg.list_accounts.return_value = [{"name": "acc1"}]
        await keepalive.svc.run_due()  # acc1 成功，记下 last_ok_at
        keepalive.tg.list_accounts.return_value = [
            {"name": "acc1"},
            {"name": "acc2"},
        ]
        delays: list[float] = []

        async def capture(delay: float) -> None:
            delays.append(delay)

        monkeypatch.setattr(keepalive.svc, "_sleep_between_accounts", capture)
        result = await keepalive.svc.run_due()
        assert result["skipped"] == 1
        assert result["kept_alive"] == 1
        # 只有一个号实际被查，不需要间隔
        assert delays == []


class TestRunBehavior:
    @pytest.mark.asyncio()
    async def test_ok_result_persisted_and_skipped_next_run(self, keepalive):
        first = await keepalive.svc.run_due()
        assert first["kept_alive"] == 1
        state = json.loads(keepalive.svc.state_file.read_text(encoding="utf-8"))
        assert state["accounts"]["acc1"]["last_ok_at"]
        assert state["last_run_at"]

        second = await keepalive.svc.run_due()
        assert second["skipped"] == 1
        assert second["checked"] == 0
        assert second["results"][0]["status"] == "skipped"
        # 硬编码 message 中文化：未到期 / 保活成功
        assert second["results"][0]["message"] == "未到期"
        assert first["results"][0]["message"] == "保活成功"

    @pytest.mark.asyncio()
    async def test_failed_status_records_error(self, keepalive):
        keepalive.tg.check_account_status.return_value = {
            "ok": False,
            "message": "session invalid",
        }
        result = await keepalive.svc.run_due()
        assert result["success"] is False
        assert result["failed"] == 1
        assert result["results"][0]["message"] == "session invalid"
        state = json.loads(keepalive.svc.state_file.read_text(encoding="utf-8"))
        assert state["accounts"]["acc1"]["last_error"] == "session invalid"
        assert "last_ok_at" not in state["accounts"]["acc1"]

    @pytest.mark.asyncio()
    async def test_check_exception_tolerated(self, keepalive):
        keepalive.tg.check_account_status.side_effect = RuntimeError("network")
        result = await keepalive.svc.run_due()
        assert result["failed"] == 1
        assert "network" in result["results"][0]["message"]

    @pytest.mark.asyncio()
    async def test_force_ignores_fresh_state(self, keepalive):
        await keepalive.svc.run_due()
        forced = await keepalive.svc.run_due(force=True)
        assert forced["kept_alive"] == 1
        assert forced["skipped"] == 0
        assert keepalive.tg.check_account_status.await_count == 2

    @pytest.mark.asyncio()
    async def test_corrupted_state_file_tolerated(self, keepalive):
        # 写入非法 JSON
        keepalive.svc.state_file.parent.mkdir(parents=True, exist_ok=True)
        keepalive.svc.state_file.write_text("not-a-json-{{", encoding="utf-8")
        loaded = keepalive.svc._load_state()
        assert loaded == {"accounts": {}}

    def test_singleton_get_service(self):
        from backend.services.device_keepalive import get_device_keepalive_service

        s1 = get_device_keepalive_service()
        s2 = get_device_keepalive_service()
        assert s1 is s2


class TestActivityRegistration:
    @pytest.mark.asyncio()
    async def test_keepalive_connects_with_updates(self, keepalive):
        """保活必须带更新通道连接并显式刷在线状态（与登录时一致），
        否则 Telegram 不算会话活跃。"""
        await keepalive.svc.run_due()
        keepalive.tg.check_account_status.assert_awaited_once()
        _, kwargs = keepalive.tg.check_account_status.await_args
        assert kwargs.get("no_updates") is False
        assert kwargs.get("mark_online") is True

    @pytest.mark.asyncio()
    async def test_due_one_day_before_interval(self, keepalive):
        """提前一天到期：距上次成功 29 天多（间隔 30）即应保活，
        避免时间戳对齐把实际间隔拖到 31 天。"""
        from datetime import datetime, timedelta, timezone

        keepalive.settings["device_keepalive_interval_days"] = 30
        last_ok = datetime.now(timezone.utc) - timedelta(days=29, hours=1)
        keepalive.svc.state_file.parent.mkdir(parents=True, exist_ok=True)
        keepalive.svc.state_file.write_text(
            json.dumps(
                {
                    "accounts": {
                        "acc1": {
                            "last_ok_at": last_ok.isoformat().replace("+00:00", "Z"),
                            "last_error": None,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        result = await keepalive.svc.run_due()
        assert result["kept_alive"] == 1
        assert result["skipped"] == 0

    @pytest.mark.asyncio()
    async def test_not_due_well_before_interval(self, keepalive):
        from datetime import datetime, timedelta, timezone

        keepalive.settings["device_keepalive_interval_days"] = 30
        last_ok = datetime.now(timezone.utc) - timedelta(days=27)
        keepalive.svc.state_file.parent.mkdir(parents=True, exist_ok=True)
        keepalive.svc.state_file.write_text(
            json.dumps(
                {
                    "accounts": {
                        "acc1": {
                            "last_ok_at": last_ok.isoformat().replace("+00:00", "Z"),
                            "last_error": None,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        result = await keepalive.svc.run_due()
        assert result["skipped"] == 1
        assert result["checked"] == 0
