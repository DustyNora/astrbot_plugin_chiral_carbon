"""运行环境检查与依赖快捷安装（轻量：标准库实现，无重型导入）。

供 WebUI 操作台的「运行环境」卡片使用：
- check_environment(): 检查 rdkit / pillow / aiohttp 是否可导入及版本号
- install_packages():  用当前解释器（sys.executable -m pip）安装依赖，安装
  完成后自动刷新 localgen 的延迟导入标记，无需重启插件即可生效。
"""

from __future__ import annotations

import asyncio
import sys
from importlib import metadata

# 允许安装的白名单（防止任意 pip 参数注入）
_INSTALLABLE = ("rdkit", "pillow", "aiohttp")

_INSTALL_TIMEOUT_S = 600


def _package_version(name: str) -> str:
    try:
        return metadata.version(name)
    except Exception:
        return ""


def check_environment() -> dict:
    """检查运行环境依赖，返回结构化结果（均可 JSON 序列化）。"""
    result = {"python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"}
    for name in _INSTALLABLE:
        ok, ver = _import_ok(name)
        result[name] = {"ok": ok, "version": ver}
    result["local_source_ready"] = bool(
        result["rdkit"]["ok"] and result["pillow"]["ok"]
    )
    return result


def _import_ok(name: str) -> tuple[bool, str]:
    """真实 import 验证（比 metadata 检查更可靠），返回 (是否可用, 版本)。"""
    try:
        if name == "rdkit":
            import rdkit  # noqa: F401

            return True, _package_version("rdkit") or getattr(rdkit, "__version__", "")
        if name == "pillow":
            import PIL  # noqa: F401

            return True, _package_version("pillow") or getattr(PIL, "__version__", "")
        if name == "aiohttp":
            import aiohttp  # noqa: F401

            return True, _package_version("aiohttp") or getattr(aiohttp, "__version__", "")
    except Exception:
        pass
    # 包元数据存在但 import 失败（安装损坏等）也如实报告
    ver = _package_version(name)
    return False, ver


def refresh_localgen() -> None:
    """安装完成后刷新 localgen 的延迟导入标记（无需重启插件）。"""
    try:
        try:
            from . import localgen
        except ImportError:  # pragma: no cover
            import localgen
        refresh = getattr(localgen, "refresh_dependencies", None)
        if refresh:
            refresh()
    except Exception:
        pass


async def install_packages(names: list[str]) -> dict:
    """用当前解释器的 pip 安装依赖（白名单校验），返回 {ok, installed, output}。"""
    requested = [n.strip().lower() for n in names or []]
    packages = list(dict.fromkeys(n for n in requested if n in _INSTALLABLE))
    if not packages:
        return {"ok": False, "installed": [], "output": "无合法的安装目标（仅支持 rdkit/pillow/aiohttp）"}

    cmd = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *packages]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except Exception as e:
        return {"ok": False, "installed": [], "output": f"无法启动 pip：{e}"}

    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=_INSTALL_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {"ok": False, "installed": [], "output": f"安装超时（>{_INSTALL_TIMEOUT_S}s），请手动在 AstrBot 环境执行：pip install {' '.join(packages)}"}

    output = (stdout or b"").decode("utf-8", errors="replace").strip()
    tail = "\n".join(output.splitlines()[-12:]) if output else "(无输出)"

    installed = []
    for name in packages:
        ok, ver = _import_ok(name)
        if ok:
            installed.append(name)
    ok = proc.returncode == 0 and len(installed) == len(packages)
    if ok:
        refresh_localgen()
    return {
        "ok": ok,
        "installed": installed,
        "output": tail or ("安装完成" if ok else f"pip 退出码 {proc.returncode}"),
    }
