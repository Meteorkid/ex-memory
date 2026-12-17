"""官方构建的 7 天试用与激活码授权（productId=ex-memory）。

本项目以 Apache-2.0 开源：源码自行编译/运行不受激活限制，许可证权利
不因本模块改变。授权门仅在官方构建显式设置 ``EX_MEMORY_OFFICIAL_BUILD=1``
时启用，收费定位为官方构建、托管、授权与支持（建议价 ¥9.9，待确认，
价格不写死为购买承诺）。到期只锁定付费功能入口，不删除或改动任何
镜像数据；``/license``、``/list``、``/export`` 等入口始终保留。

授权 API（base URL 可用 ``EX_MEMORY_LICENSE_API_BASE`` 覆盖，无硬编码密钥）：
POST {base}/trial|activate|refresh|deactivate
body 含 productId/deviceId/deviceName，activate 加 code，
refresh/deactivate 加 deviceToken，返回 lease + deviceToken。
激活码最多绑定 3 台设备（服务端强制），可解绑后在其它设备激活。
"""

from __future__ import annotations

import json
import os
import platform
import socket
import tempfile
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

PRODUCT_ID = "ex-memory"
DEFAULT_API_BASE = "https://www.imagentx.top/api/software-licenses"
TRIAL_DAYS = 7
OFFLINE_GRACE_DAYS = 3
MAX_DEVICES = 3
SUGGESTED_PRICE_CNY = "¥9.9（待确认）"

Transport = Callable[[str, dict[str, Any]], dict[str, Any]]


class LicenseError(Exception):
    """带中文提示的授权错误。"""


class LicenseLocked(LicenseError):
    """试用/授权已到期，付费功能锁定（数据保留）。"""


class LicenseNetworkError(LicenseError):
    """无法连接授权服务器（可走离线宽限）。"""


@dataclass
class LicenseStatus:
    state: str  # not_required|trial|licensed|grace|locked|unactivated
    message: str
    expires_at: Optional[datetime] = None

    @property
    def allowed(self) -> bool:
        return self.state in ("not_required", "trial", "licensed", "grace")


def is_official_build(env: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if env is None else env
    return env.get("EX_MEMORY_OFFICIAL_BUILD", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def api_base(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    return env.get("EX_MEMORY_LICENSE_API_BASE", DEFAULT_API_BASE).rstrip("/")


def default_state_path(env: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if env is None else env
    override = env.get("EX_MEMORY_LICENSE_STATE", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".ex-memory" / "software-license.json"


def _parse_time(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # 秒或毫秒时间戳
        ts = value / 1000 if value > 10_000_000_000 else value
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _lease_expiry(lease: dict[str, Any]) -> Optional[datetime]:
    for key in ("expiresAt", "expires_at", "validUntil", "trialEndsAt", "endAt"):
        parsed = _parse_time(lease.get(key))
        if parsed is not None:
            return parsed
    return None


def _lease_kind(lease: dict[str, Any]) -> str:
    raw = str(
        lease.get("kind") or lease.get("type") or lease.get("plan") or ""
    ).lower()
    if "trial" in raw:
        return "trial"
    return "licensed"


def chinese_error(payload: Any, status_code: Optional[int] = None) -> str:
    text = ""
    if isinstance(payload, dict):
        text = " ".join(
            str(payload.get(k, "")) for k in ("code", "error", "message", "detail")
        ).lower()
    else:
        text = str(payload or "").lower()
    if any(k in text for k in ("device_limit", "max_device", "too many device")) or (
        "device" in text and ("3" in text or "limit" in text)
    ):
        return (
            f"激活失败：该激活码已绑定 {MAX_DEVICES} 台设备（上限）。"
            "请先在旧设备执行 /license deactivate 解绑，再在本机激活。"
        )
    if any(k in text for k in ("invalid_code", "invalid code", "not_found", "not found")):
        return "激活失败：激活码无效，请核对后重试（注意不要带空格）。"
    if any(k in text for k in ("revoked", "disabled", "banned")):
        return "授权已被撤销或停用，请联系支持核实；你的本地数据未被删除。"
    if any(k in text for k in ("trial_used", "trial already", "already_tried")):
        return (
            "本机 7 天试用已用完。请输入激活码继续使用：/license activate <激活码>；"
            "本地数据保留，可用 /list 查看、/export 导出。"
        )
    if "expired" in text:
        return (
            "授权已到期。请输入激活码继续使用：/license activate <激活码>；"
            "本地数据保留，可用 /list 查看、/export 导出。"
        )
    if status_code == 429:
        return "请求过于频繁，请稍后再试。"
    return "授权服务器返回异常，请稍后重试；本地数据未受影响。"


class SoftwareLicense:
    """官方构建授权状态机。transport/clock 可注入以便测试。"""

    def __init__(
        self,
        state_path: Optional[Path] = None,
        env: Optional[dict[str, str]] = None,
        transport: Optional[Transport] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._env = env
        self.state_path = state_path or default_state_path(env)
        self._transport = transport or self._http_transport
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # ---- 状态存取 -----------------------------------------------------
    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, state: dict[str, Any]) -> None:
        state["lastSeenAt"] = _iso(self._now(state))
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.state_path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh, ensure_ascii=False, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.state_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _now(self, state: Optional[dict[str, Any]] = None) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        # 防系统时钟回拨延长试用：以见过的最晚时间为准。
        last = _parse_time((state or {}).get("lastSeenAt"))
        return max(now, last) if last else now

    def _device(self, state: dict[str, Any]) -> dict[str, Any]:
        if not state.get("deviceId"):
            state["deviceId"] = str(uuid.uuid4())
        state.setdefault(
            "deviceName",
            f"{socket.gethostname() or 'unknown'} ({platform.system()})",
        )
        return state

    # ---- 网络 ---------------------------------------------------------
    def _http_transport(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{api_base(self._env)}/{action}"
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                payload = json.loads(response.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8") or "{}")
            except (ValueError, OSError):
                payload = {}
            raise LicenseError(chinese_error(payload, exc.code)) from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise LicenseNetworkError(
                "无法连接授权服务器，请检查网络后重试。"
            ) from exc
        return payload if isinstance(payload, dict) else {}

    def _post(self, action: str, state: dict[str, Any], **extra: Any) -> dict[str, Any]:
        body: dict[str, Any] = {
            "productId": PRODUCT_ID,
            "deviceId": state["deviceId"],
            "deviceName": state["deviceName"],
        }
        body.update(extra)
        return self._transport(action, body)

    def _apply_response(
        self, state: dict[str, Any], payload: dict[str, Any]
    ) -> dict[str, Any]:
        lease = payload.get("lease") if isinstance(payload.get("lease"), dict) else payload
        token = payload.get("deviceToken") or payload.get("device_token")
        if token:
            state["deviceToken"] = token
        if isinstance(lease, dict) and lease:
            state["lease"] = lease
        state["lastRefreshAt"] = _iso(self._now(state))
        return state

    # ---- 状态判定 -----------------------------------------------------
    def evaluate(
        self, state: Optional[dict[str, Any]] = None, *, offline: bool = False
    ) -> LicenseStatus:
        if not is_official_build(self._env):
            return LicenseStatus(
                "not_required",
                "源码自行编译/运行不受激活限制（Apache-2.0）；"
                "授权门仅适用于官方构建。",
            )
        state = self._load() if state is None else state
        now = self._now(state)
        lease = state.get("lease") if isinstance(state.get("lease"), dict) else None
        if lease:
            status = str(lease.get("status", "active")).lower()
            if status in ("revoked", "disabled", "expired", "invalid"):
                return LicenseStatus("locked", chinese_error({"code": status}))
            expiry = _lease_expiry(lease)
            kind = _lease_kind(lease)
            if expiry is None or expiry > now:
                label = "试用中" if kind == "trial" else "已激活"
                suffix = f"，有效期至 {expiry.date().isoformat()}" if expiry else "（长期有效）"
                return LicenseStatus(kind, f"{label}{suffix}。", expiry)
            if offline and now <= expiry + timedelta(days=OFFLINE_GRACE_DAYS):
                return LicenseStatus(
                    "grace",
                    f"授权已到期但处于 {OFFLINE_GRACE_DAYS} 天离线宽限期，"
                    "联网后将自动复核；也可立即输入激活码："
                    "/license activate <激活码>。",
                    expiry,
                )
            return LicenseStatus(
                "locked",
                "试用/授权已到期，付费功能已锁定；本地数据保留，"
                "可用 /list 查看、/export 导出。输入激活码继续使用："
                f"/license activate <激活码>（官方构建建议价 {SUGGESTED_PRICE_CNY}，"
                f"最多绑定 {MAX_DEVICES} 台，可解绑）。",
                expiry,
            )
        local_start = _parse_time(state.get("localTrialStartedAt"))
        if local_start:
            expiry = local_start + timedelta(days=TRIAL_DAYS)
            if expiry > now:
                return LicenseStatus(
                    "trial",
                    f"离线试用中，有效期至 {expiry.date().isoformat()}；"
                    "联网后将与授权服务器同步。",
                    expiry,
                )
            return LicenseStatus(
                "locked",
                "7 天试用已到期，付费功能已锁定；本地数据保留，"
                "可用 /list 查看、/export 导出。输入激活码继续使用："
                "/license activate <激活码>。",
                expiry,
            )
        return LicenseStatus(
            "unactivated",
            f"官方构建首次启动可享 {TRIAL_DAYS} 天试用；"
            "也可直接输入激活码：/license activate <激活码>。",
        )

    def status(self) -> LicenseStatus:
        return self.evaluate()

    # ---- 动作 ---------------------------------------------------------
    def ensure_entitlement(self) -> LicenseStatus:
        """启动/付费功能入口调用：开试用、刷新或判定锁定。"""
        if not is_official_build(self._env):
            return self.evaluate()
        state = self._device(self._load())
        current = self.evaluate(state)
        if current.state in ("trial", "licensed"):
            # 有 token 时尽力刷新；离线不打断有效期内使用。
            if state.get("deviceToken"):
                try:
                    payload = self._post(
                        "refresh", state, deviceToken=state["deviceToken"]
                    )
                    self._save(self._apply_response(state, payload))
                    return self.evaluate()
                except LicenseNetworkError:
                    return current
                except LicenseError:
                    raise
            return current
        if state.get("deviceToken"):
            try:
                payload = self._post("refresh", state, deviceToken=state["deviceToken"])
            except LicenseNetworkError:
                grace = self.evaluate(state, offline=True)
                if grace.allowed:
                    return grace
                raise LicenseLocked(
                    "授权已到期且离线宽限已结束，付费功能已锁定；"
                    "本地数据保留。联网刷新或输入激活码："
                    "/license activate <激活码>。"
                ) from None
            self._save(self._apply_response(state, payload))
            refreshed = self.evaluate()
            if not refreshed.allowed:
                raise LicenseLocked(refreshed.message)
            return refreshed
        if current.state == "locked":
            # 本地离线试用已用完：不向服务器再要一份新试用，避免重置。
            raise LicenseLocked(current.message)
        # 首次启动：向服务器开 7 天试用；离线则本地计时，联网后同步且不延长。
        try:
            payload = self._post("trial", state)
        except LicenseNetworkError:
            state.setdefault("localTrialStartedAt", _iso(self._now(state)))
            self._save(state)
            return self.evaluate()
        state = self._apply_response(state, payload)
        local_start = _parse_time(state.get("localTrialStartedAt"))
        lease = state.get("lease") if isinstance(state.get("lease"), dict) else None
        if local_start and lease and _lease_kind(lease) == "trial":
            cap = local_start + timedelta(days=TRIAL_DAYS)
            expiry = _lease_expiry(lease)
            if expiry is None or expiry > cap:
                lease["expiresAt"] = _iso(cap)
        self._save(state)
        result = self.evaluate()
        if not result.allowed:
            raise LicenseLocked(result.message)
        return result

    def activate(self, code: str) -> LicenseStatus:
        code = (code or "").strip()
        if not code:
            raise LicenseError("请输入激活码：/license activate <激活码>。")
        state = self._device(self._load())
        payload = self._post("activate", state, code=code)
        self._save(self._apply_response(state, payload))
        result = self.evaluate()
        if not result.allowed:
            raise LicenseLocked(result.message)
        return result

    def refresh(self) -> LicenseStatus:
        state = self._device(self._load())
        if not state.get("deviceToken"):
            return self.ensure_entitlement()
        payload = self._post("refresh", state, deviceToken=state["deviceToken"])
        self._save(self._apply_response(state, payload))
        return self.evaluate()

    def deactivate(self) -> LicenseStatus:
        """解绑本机（释放 3 台名额之一）；失败不假装已解绑。"""
        state = self._device(self._load())
        if not state.get("deviceToken"):
            raise LicenseError("本机尚未激活，无需解绑。")
        self._post("deactivate", state, deviceToken=state["deviceToken"])
        state.pop("deviceToken", None)
        state.pop("lease", None)
        # 保留 deviceId 与本地试用起点，防止解绑后重置试用。
        self._save(state)
        return LicenseStatus(
            "unactivated",
            "已解绑本机，名额已释放；本地数据保留。"
            "如需继续使用，请输入激活码：/license activate <激活码>。",
        )


def default_license() -> SoftwareLicense:
    return SoftwareLicense()
