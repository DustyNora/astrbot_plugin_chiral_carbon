"""运行环境检查与依赖快捷安装（轻量：标准库实现，无重型导入）。

供 WebUI 操作台的「运行环境」卡片使用：
- check_environment(): 检查 rdkit / pillow / aiohttp 是否可导入及版本号；
  区分「未安装」与「已安装但导入失败」并返回失败原因
- install_packages():  用当前解释器（sys.executable -m pip）安装依赖，安装
  完成后自动刷新 localgen 的延迟导入标记，无需重启插件即可生效
"""

from __future__ import annotations

import asyncio
import importlib
import os
import site
import sys
from importlib import metadata

# 允许安装的白名单（防止任意 pip 参数注入）
_INSTALLABLE = ("rdkit", "pillow", "aiohttp")

# 发行包名（RDKit 旧版发行名为 rdkit-pypi）与导入时使用的模块名
_DIST_NAMES = {
    "rdkit": ("rdkit", "rdkit-pypi"),
    "pillow": ("pillow",),
    "aiohttp": ("aiohttp",),
}
_IMPORT_NAMES = {"rdkit": "rdkit", "pillow": "PIL", "aiohttp": "aiohttp"}

# 实际会被插件用到的子模块：只探测顶层包会漏掉「装了包但子模块损坏」的情况
_EXTRA_MODULES = {
    "rdkit": (
        "rdkit.Chem",
        "rdkit.Chem.Draw",
        "rdkit.Chem.Draw.rdMolDraw2D",
        "rdkit.Chem.rdCIPLabeler",
        "rdkit.Chem.Descriptors",
        "rdkit.Chem.rdMolDescriptors",
        "rdkit.Chem.EnumerateStereoisomers",
    ),
    "pillow": ("PIL.Image", "PIL.ImageDraw", "PIL.ImageFont"),
    "aiohttp": (),
}

_INSTALL_TIMEOUT_S = 600


def _package_version(name: str) -> str:
    for dist in _DIST_NAMES.get(name, (name,)):
        try:
            return metadata.version(dist)
        except Exception:
            continue
    return ""


def _ensure_site_paths() -> None:
    """确保用户级 site-packages 在当前进程可见并刷新导入缓存。

    pip 在无写权限的环境会自动回退为 --user 安装；如果该目录在解释器启动后
    才创建，当前进程的 sys.path 不会包含它，安装成功后仍会被误判为未安装。
    """
    try:
        user_site = site.getusersitepackages()
        if user_site and os.path.isdir(user_site) and user_site not in sys.path:
            site.addsitedir(user_site)
    except Exception:
        pass
    try:
        importlib.invalidate_caches()
    except Exception:
        pass


def _probe(name: str) -> dict:
    """真实 import 探测，返回 {ok, installed, version, error}。"""
    _ensure_site_paths()
    version = _package_version(name)
    error = ""
    ok = False
    module_name = _IMPORT_NAMES.get(name, name)
    try:
        module = importlib.import_module(module_name)
        ok = True
        if not version:
            version = str(getattr(module, "__version__", "") or "")
        for extra in _EXTRA_MODULES.get(name, ()):
            try:
                importlib.import_module(extra)
            except Exception as e:
                ok = False
                error = f"{type(e).__name__}: {e}（模块 {extra}）"
                break
    except Exception as e:
        error = f"{type(e).__name__}: {e}"[:300]
    return {
        "ok": ok,
        "installed": bool(ok or version),
        "version": version,
        "error": "" if ok else error[:300],
    }


def check_environment() -> dict:
    """检查运行环境依赖，返回结构化结果（均可 JSON 序列化）。"""
    result = {"python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"}
    for name in _INSTALLABLE:
        result[name] = _probe(name)
    result["local_source_ready"] = bool(
        result["rdkit"]["ok"] and result["pillow"]["ok"]
    )
    return result


def _import_ok(name: str) -> tuple[bool, str]:
    """兼容旧调用：返回 (是否可导入, 版本)。"""
    info = _probe(name)
    return info["ok"], info["version"]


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


async def install_packages(names: list[str], *, force: bool = False) -> dict:
    """用当前解释器的 pip 安装依赖（白名单校验），返回 {ok, installed, output}。

    force=True 时使用 --upgrade --force-reinstall，用于修复「已安装但导入失败」
    （例如依赖版本冲突、文件损坏）的情况。
    """
    requested = [str(n).strip().lower() for n in names or []]
    packages = list(dict.fromkeys(n for n in requested if n in _INSTALLABLE))
    if not packages:
        return {
            "ok": False,
            "installed": [],
            "output": "无合法的安装目标（仅支持 rdkit/pillow/aiohttp）",
            "restart_required": False,
        }

    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--quiet",
        "--disable-pip-version-check",
    ]
    if force:
        cmd += ["--upgrade", "--force-reinstall"]
    cmd += packages
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except Exception as e:
        return {
            "ok": False,
            "installed": [],
            "output": f"无法启动 pip：{e}",
            "restart_required": False,
        }

    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=_INSTALL_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {
            "ok": False,
            "installed": [],
            "output": f"安装超时（>{_INSTALL_TIMEOUT_S}s），请手动在 AstrBot 环境执行：pip install {' '.join(packages)}",
            "restart_required": False,
        }

    output = (stdout or b"").decode("utf-8", errors="replace").strip()
    tail = "\n".join(output.splitlines()[-12:]) if output else "(无输出)"

    # pip 可能把包装进用户级 site-packages，先补进 sys.path 再探测
    _ensure_site_paths()
    installed = []
    for name in packages:
        info = _probe(name)
        if info["ok"]:
            installed.append(name)
    ok = proc.returncode == 0 and len(installed) == len(packages)
    # pip 成功但当前进程仍无法导入：通常是 numpy 等依赖已被旧进程加载，需要重启
    restart_required = proc.returncode == 0 and not ok
    if ok:
        refresh_localgen()
    return {
        "ok": ok,
        "installed": installed,
        "output": tail or ("安装完成" if ok else f"pip 退出码 {proc.returncode}"),
        "restart_required": restart_required,
    }
