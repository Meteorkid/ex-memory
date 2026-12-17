"""官方构建 7 天试用 + 激活码：状态机、离线宽限、解绑与中文提示。"""

from datetime import datetime, timedelta, timezone

import pytest

from core.software_license import (
    LicenseError,
    LicenseLocked,
    LicenseNetworkError,
    SoftwareLicense,
    chinese_error,
)

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
OFFICIAL = {"EX_MEMORY_OFFICIAL_BUILD": "1"}


def make(tmp_path, transport, env=None, now=NOW):
    return SoftwareLicense(
        state_path=tmp_path / "license.json",
        env=OFFICIAL if env is None else env,
        transport=transport,
        clock=lambda: now,
    )


def lease(days, kind="trial"):
    return {
        "lease": {
            "status": "active",
            "kind": kind,
            "expiresAt": (NOW + timedelta(days=days)).isoformat(),
        },
        "deviceToken": "tok-1",
    }


def test_source_build_not_gated(tmp_path):
    def boom(action, body):  # pragma: no cover - 不应被调用
        raise AssertionError(action)

    lic = make(tmp_path, boom, env={})
    status = lic.ensure_entitlement()
    assert status.state == "not_required"
    assert status.allowed
    assert "Apache-2.0" in status.message


def test_first_launch_starts_7_day_trial(tmp_path):
    calls = []

    def transport(action, body):
        calls.append((action, body))
        assert action == "trial"
        assert body["productId"] == "ex-memory"
        assert body["deviceId"] and body["deviceName"]
        return lease(7)

    status = make(tmp_path, transport).ensure_entitlement()
    assert status.state == "trial"
    assert status.expires_at == NOW + timedelta(days=7)
    assert len(calls) == 1


def test_offline_first_launch_local_trial_then_locks(tmp_path):
    def offline(action, body):
        raise LicenseNetworkError("无法连接授权服务器，请检查网络后重试。")

    lic = make(tmp_path, offline)
    assert lic.ensure_entitlement().state == "trial"
    later = make(tmp_path, offline, now=NOW + timedelta(days=8))
    with pytest.raises(LicenseLocked) as exc:
        later.ensure_entitlement()
    assert "数据保留" in str(exc.value)
    assert "/license activate" in str(exc.value)


def test_activate_and_deactivate_releases_device(tmp_path):
    actions = []

    def transport(action, body):
        actions.append((action, body))
        if action == "activate":
            assert body["code"] == "ABCD-1234"
            return lease(3650, kind="licensed")
        assert action == "deactivate"
        assert body["deviceToken"] == "tok-1"
        return {"ok": True}

    lic = make(tmp_path, transport)
    assert lic.activate(" ABCD-1234 ").state == "licensed"
    result = lic.deactivate()
    assert result.state == "unactivated"
    assert "已解绑" in result.message
    assert [a for a, _ in actions] == ["activate", "deactivate"]


def test_expired_lease_offline_grace_3_days(tmp_path):
    state = {"online": True}

    def transport(action, body):
        if not state["online"]:
            raise LicenseNetworkError("offline")
        return lease(7)

    lic = make(tmp_path, transport)
    lic.ensure_entitlement()
    state["online"] = False
    grace = make(tmp_path, transport, now=NOW + timedelta(days=9))
    assert grace.ensure_entitlement().state == "grace"
    locked = make(tmp_path, transport, now=NOW + timedelta(days=11))
    with pytest.raises(LicenseLocked):
        locked.ensure_entitlement()


def test_device_limit_and_invalid_code_chinese():
    assert "3 台" in chinese_error({"code": "device_limit_reached"})
    assert "解绑" in chinese_error({"code": "device_limit_reached"})
    assert "激活码无效" in chinese_error({"code": "invalid_code"})
    assert "试用已用完" in chinese_error({"code": "trial_used"})


def test_activate_empty_code(tmp_path):
    lic = make(tmp_path, lambda a, b: {})
    with pytest.raises(LicenseError):
        lic.activate("  ")
