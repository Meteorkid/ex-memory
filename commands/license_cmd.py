"""/license — 官方构建 7 天试用与激活码（源码自行编译不受限）。"""

from commands import register
from core.software_license import (
    MAX_DEVICES,
    SUGGESTED_PRICE_CNY,
    LicenseError,
    default_license,
)


def cmd_license(arg: str = ""):
    parts = (arg or "").strip().split(maxsplit=1)
    action = parts[0].lower() if parts else "status"
    lic = default_license()
    try:
        if action in ("status", ""):
            status = lic.status()
            print(status.message)
            print(
                f"官方构建建议价 {SUGGESTED_PRICE_CNY}，激活码最多绑定 "
                f"{MAX_DEVICES} 台设备，可解绑。用法："
                "/license activate <激活码> | /license refresh | "
                "/license deactivate"
            )
        elif action == "activate":
            code = parts[1] if len(parts) > 1 else ""
            print(lic.activate(code).message)
        elif action == "refresh":
            print(lic.refresh().message)
        elif action == "deactivate":
            print(lic.deactivate().message)
        else:
            print(
                "用法：/license [status] | /license activate <激活码> | "
                "/license refresh | /license deactivate"
            )
    except LicenseError as exc:
        print(str(exc))


register("license", cmd_license)
