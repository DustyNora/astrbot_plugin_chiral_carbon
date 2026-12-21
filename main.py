"""Chiral carbon verification —— 手性碳入群验证插件。

用有机化学知识守护你的群聊：新成员入群时发送分子结构图，要求在限定时间内
找出含手性碳原子的区域。答错次数用完或超时可自动踢出。

- 默认使用本地题源（内置分子库 + RDKit 离线渲染），不依赖外部 API；
  也可选配远程题源（carbonApiUrl 留空即不启用），支持全局与分群独立设置
- 题目生成失败时自动降级为数字（数学题）验证
- 额外附带 /chiral smiles <SMILES> 命令，可离线分析 SMILES 的手性碳（需 RDKit）

平台支持：主要面向 QQ（aiocqhttp / OneBot v11，如 Napcat、Lagrange 等）。
入群事件依赖 OneBot 的 group_increase 通知，其他平台通常无法触发入群验证。
"""

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

try:  # 插件包内相对导入；独立脚本回退为直接导入
    from .chiral import analyze_chirality
    from . import env_check
    from .qq_media import (
        mute_group_member,
        mute_group_member_until,
        recall_group_message,
        remove_group_members,
        send_group_markdown_keyboard,
        unmute_group_member,
        upload_material_image,
    )
    from .storage import DEFAULT_GROUP_CONFIG, Storage
    from .verifier import (
        STATUS_EXPIRED,
        STATUS_FAILED,
        VERIFY_CARBON,
        VERIFY_MATH,
        Verifier,
        build_grid_codes,
    )
except ImportError:  # pragma: no cover
    from chiral import analyze_chirality
    import env_check
    from qq_media import (
        mute_group_member,
        mute_group_member_until,
        recall_group_message,
        remove_group_members,
        send_group_markdown_keyboard,
        unmute_group_member,
        upload_material_image,
    )
    from storage import DEFAULT_GROUP_CONFIG, Storage
    from verifier import (
        STATUS_EXPIRED,
        STATUS_FAILED,
        VERIFY_CARBON,
        VERIFY_MATH,
        Verifier,
        build_grid_codes,
    )

try:  # Web API 请求/响应 helper（AstrBot v4.16+）；缺失时回退为直接返回 dict
    from astrbot.api.web import json_response

    try:
        from astrbot.api.web import error_response, request as _web_request
    except ImportError:  # pragma: no cover
        error_response = None
        _web_request = None
except ImportError:  # pragma: no cover
    json_response = None
    error_response = None
    _web_request = None

# 插件名与版本（用于 Web API 路由前缀与监控面板展示）
PLUGIN_NAME = "astrbot_plugin_chiral_carbon"
PLUGIN_VERSION = "0.1.3"

# 插件数据目录（遵循 AstrBot 规范：持久化数据存于 data 目录）
PLUGIN_DATA_DIR = os.path.join("data", "plugin_data", PLUGIN_NAME)

# 默认全局设置（与 _conf_schema.json 对应，config 缺失时使用）
DEFAULT_SETTINGS = {
    # 旧版全局开关字段（已合并进 groupPermissionMode，仅作兼容同步）
    "enabled": True,
    # 群聊权限模式（第一道门槛，含全局停用）：
    # none=所有群、whitelist=仅列表内、blacklist=屏蔽列表内、disabled=全局停用
    "groupPermissionMode": "none",
    # 群组白/黑名单：可填完整 UMO（aiocqhttp:GroupMessage:123456）或只填群号/openid
    "groupList": [],
    # 题源默认本地生成；远程 API 为可选项，地址留空即不启用
    "carbonApiUrl": "",
    "apiTimeout": 10000,
    "verifyTimeout": 120,
    "maxAttempts": 3,
    "recallWrongAnswer": True,
    "questionSource": "local",
    "localChiralCount": "",  # 本地题源手性碳区域数量："2"=固定、"2-4"=区间、空=随机
    "penaltyMode": "kick",  # 验证失败/超时惩罚：none=不处理、kick=移出群、ban=禁言
    "banDays": 30,  # 禁言天数（1~30，仅 ban 模式生效）
    "muteDuringVerify": True,  # 验证期间禁言（通过后解除）
    "sendButtons": True,
    "sendAt": True,
    "buttonGridCols": "ABCDE",
    "buttonGridRows": 3,
    "reminderBeforeTimeout": 60,
    "masterAccounts": [],
    "verifyPassText": "验证通过，欢迎加入本群~",
    "welcomeText": "欢迎加入本群，本群已开启验证",
    "verifyFailText": "验证失败，你错太多次啦！",
    "verifyTimeoutText": "验证超时啦！请重新申请入群~",
    "mathPrompt": "请在 {timeout} 秒内发送 {expression} 的计算结果~",
    "carbonPrompt": (
        "上图中有一块或多块区域含有手性碳原子\n"
        "为了加入本群，你需要在 {timeout} 秒内正确找出{modeHint}\n"
        "回答时，直接发送区域代号即可，多个区域用空格或逗号隔开\n"
        "提示：本图共有 {regionCount} 块手性碳区域~"
    ),
    "wrongAnswerText": "回答错了呢，你还有 {remaining} 次机会，再试试看？",
    "timeoutReminder": "小朋友，你还有 {seconds} 秒的时间完成验证噢~",
    "memberLeftText": "害，怎么跑路了",
    "bypassText": "已绕过验证，欢迎加入本群~",
}

# 机器人缺少群管理权限时的提示冷却（秒）：同一群 6 小时内最多提示一次
_PERM_WARN_COOLDOWN = 6 * 3600

# 疑似命令消息的前缀（不作为验证答案处理）
_COMMAND_GUARD_RE = re.compile(r"^\s*(?:[/!.．]|chiral\b|手性碳\b)", re.IGNORECASE)
# 疑似答案：区域代号（字母/数字）与分隔符的组合
_ANSWER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9,，、;；\s]*$")

# WebUI 操作台可编辑的配置项白名单（key: "bool" | "int" | "str"）
_WEBUI_SETTINGS = {
    "groupPermissionMode": "str",
    "groupList": "list",
    "questionSource": "str",
    "localChiralCount": "str",
    "verifyTimeout": "int",
    "maxAttempts": "int",
    "reminderBeforeTimeout": "int",
    "recallWrongAnswer": "bool",
    "sendButtons": "bool",
    "sendAt": "bool",
    "penaltyMode": "str",
    "banDays": "int",
    "muteDuringVerify": "bool",
    "carbonApiUrl": "str",
}
# int 配置项的取值范围（越界自动截断）
_WEBUI_INT_RANGE = {
    "verifyTimeout": (30, 600),
    "maxAttempts": (1, 10),
    "reminderBeforeTimeout": (10, 300),
    "banDays": (1, 30),
}


class ChiralCarbonVerification(Star):
    """手性碳入群验证插件。"""

    def __init__(self, context: Context, config: Optional[dict] = None):
        super().__init__(context)
        self._config_obj = config  # 原始配置对象（AstrBotConfig，可 save_config 写回）
        settings = dict(DEFAULT_SETTINGS)
        if isinstance(config, dict):
            settings.update({k: v for k, v in config.items() if v is not None})
        self.settings = settings
        # 兼容旧配置：原 enabled=false 合并为 groupPermissionMode="disabled"
        mode = str(settings.get("groupPermissionMode", "none") or "none").strip().lower()
        if mode not in ("none", "whitelist", "blacklist", "disabled"):
            mode = "none"
        if settings.get("enabled") is False and mode != "disabled":
            mode = "disabled"
        settings["groupPermissionMode"] = mode
        settings["enabled"] = mode != "disabled"
        if isinstance(config, dict):
            config["groupPermissionMode"] = mode
            config["enabled"] = mode != "disabled"
        self.storage = Storage(PLUGIN_DATA_DIR)
        # 群 → 上次「缺少管理员权限」提示的时间戳（避免每次验证都刷屏）
        self._perm_warn_at: dict = {}
        # 失效/越权按钮提示节流：(group, user, reason) → 上次提示时间
        self._button_notice_at: dict = {}
        self.verifier = Verifier(
            storage=self.storage,
            settings=self.settings,
            send_to_session=self._send_text_to_session,
            kick_user=self._apply_penalty,
        )
        logger.info("Chiral carbon verification 插件已加载。")

    async def initialize(self):
        # 注册操作台 Web API（views/dashboard 前端通过 bridge.apiGet/apiPost 调用，
        # endpoint 不带插件名前缀）
        routes = (
            (f"/{PLUGIN_NAME}/dashboard", self._api_dashboard, ["GET"]),
            (f"/{PLUGIN_NAME}/config/save", self._api_config_save, ["POST"]),
            (f"/{PLUGIN_NAME}/session/cancel", self._api_session_cancel, ["POST"]),
            (f"/{PLUGIN_NAME}/group/config", self._api_group_config, ["POST"]),
            (f"/{PLUGIN_NAME}/env", self._api_env, ["GET"]),
            (f"/{PLUGIN_NAME}/env/install", self._api_env_install, ["POST"]),
        )
        for route, handler, methods in routes:
            try:
                self.context.register_web_api(route, handler, methods, handler.__doc__ or "")
            except Exception as e:
                logger.warning("注册 Web API %s 失败：%s", route, e)

        # 启动时输出环境检查结果（本地题源可用性一目了然）
        env = env_check.check_environment()

        def _dep_text(key: str) -> str:
            dep = env.get(key, {})
            if dep.get("ok"):
                return "✅ " + str(dep.get("version", ""))
            if dep.get("installed"):
                return f"⚠️ 已安装但导入失败：{dep.get('error', '')}"
            return "❌ 未安装"

        logger.info(
            "[chiral] 环境检查：Python %s | rdkit=%s pillow=%s aiohttp=%s | 本地题源=%s",
            env.get("python", "?"),
            _dep_text("rdkit"),
            _dep_text("pillow"),
            _dep_text("aiohttp"),
            "可用" if env["local_source_ready"] else "不可用（题源将降级，可在 WebUI 一键安装）",
        )

    async def terminate(self):
        await self.verifier.shutdown()
        logger.info("Chiral carbon verification 插件已卸载。")

    # ================= 监控面板 Web API =================

    async def _cancel_sessions_matching(self, should_cancel) -> int:
        """取消匹配的验证会话，并解除插件在验证期间设置的禁言。

        should_cancel(gid, snapshot, session) -> bool
        """
        cancelled = 0
        for item in self.verifier.snapshot_sessions():
            gid = str(item.get("group_id", ""))
            uid = str(item.get("user_id", ""))
            session = self.verifier.get_session(gid, uid)
            if session is None or not should_cancel(gid, item, session):
                continue
            if self.verifier.cancel_session(gid, uid):
                cancelled += 1
                if not getattr(session, "is_test", False):
                    await self._unmute_session_user(session)
        return cancelled

    async def _cancel_group_sessions(self, group_id: str) -> int:
        """取消指定群的所有验证会话；解除插件在验证期间设置的禁言。"""
        target = str(group_id)
        return await self._cancel_sessions_matching(
            lambda gid, _item, _session: gid == target
        )

    async def _cancel_disallowed_sessions(self) -> int:
        """按当前全局/分群开关和白黑名单清理不再允许的进行中会话。"""

        def is_disallowed(gid: str, item: dict, _session) -> bool:
            group_cfg = self.storage.get_group_config(gid)
            allowed = (
                self._verification_enabled()
                and bool(group_cfg.get("enabled", True))
                and self._group_permission_allowed(gid, str(item.get("umo", "")))
            )
            return not allowed

        cancelled = await self._cancel_sessions_matching(is_disallowed)
        if cancelled:
            logger.info("[chiral] 权限范围变更，已取消 %d 个不再允许的验证会话", cancelled)
        return cancelled

    async def _api_dashboard(self):
        """监控面板数据端点（GET，由 views/dashboard 前端调用）。"""
        records = self.storage.get_records()
        sessions = self.verifier.snapshot_sessions()

        # 群配置 + 各群统计（一次读盘、一次聚合，避免逐群重复读取记录文件）
        overview = self.storage.aggregate_stats(records)
        group_configs = self.storage.all_group_configs()
        group_ids = set(group_configs.keys())
        group_ids.update(self._listed_group_ids())
        records_by_group: dict = {}
        for r in records:
            gid = str(r.get("group_id", ""))
            if gid:
                group_ids.add(gid)
                records_by_group.setdefault(gid, []).append(r)
        for s in sessions:
            gid = str(s.get("group_id", ""))
            if gid:
                group_ids.add(gid)
        groups = []
        for gid in sorted(group_ids):
            cfg = group_configs.get(gid, dict(DEFAULT_GROUP_CONFIG))
            groups.append(
                {
                    "group_id": gid,
                    "enabled": bool(cfg.get("enabled", True)),
                    "useCarbonMode": bool(cfg.get("useCarbonMode", True)),
                    "hardMode": bool(cfg.get("hardMode", False)),
                    "showHint": bool(cfg.get("showHint", True)),
                    "questionSource": str(cfg.get("questionSource", "") or ""),
                    "carbonApiUrl": str(cfg.get("carbonApiUrl", "") or ""),
                    "stats": self.storage.aggregate_stats(records_by_group.get(gid, [])),
                }
            )

        # 最近 20 条记录
        recent = sorted(
            records, key=lambda r: r.get("created_at", 0), reverse=True
        )[:20]

        payload = {
            "plugin": {
                "name": PLUGIN_NAME,
                "version": PLUGIN_VERSION,
                "enabled": self._verification_enabled(),
                "carbonApiUrl": str(self.settings.get("carbonApiUrl", "") or ""),
                "verifyTimeout": int(self.settings.get("verifyTimeout", 120)),
                "maxAttempts": int(self.settings.get("maxAttempts", 3)),
                "penaltyMode": str(
                    self._effective_penalty_mode()
                ),
                "banDays": int(self.settings.get("banDays", 30)),
            },
            "settings": {
                k: self.settings.get(k, DEFAULT_SETTINGS.get(k))
                for k in _WEBUI_SETTINGS
            },
            "overview": overview,
            "active_sessions": len(sessions),
            "group_count": len(groups),
            "groups": groups,
            "sessions": sessions,
            "recent": recent,
            "generated_at": time.time(),
        }
        return json_response(payload) if json_response else payload

    async def _api_config_save(self):
        """保存全局配置（POST；仅接受 _WEBUI_SETTINGS 白名单内的键）。"""
        payload = await _web_request.json(default={}) if _web_request else {}
        if not isinstance(payload, dict):
            payload = {}
        saved, errors = [], []
        for key, value in payload.items():
            kind = _WEBUI_SETTINGS.get(key)
            if kind is None:
                errors.append({"key": key, "reason": "不在可编辑白名单内"})
                continue
            try:
                if kind == "bool":
                    if isinstance(value, bool):
                        norm = value
                    elif isinstance(value, (int, float)) and value in (0, 1):
                        norm = bool(value)
                    elif isinstance(value, str):
                        token = value.strip().lower()
                        if token in ("true", "1", "yes", "on", "是", "开启"):
                            norm = True
                        elif token in ("false", "0", "no", "off", "否", "关闭"):
                            norm = False
                        else:
                            raise ValueError("布尔值格式不合法")
                    else:
                        raise ValueError("布尔值格式不合法")
                elif kind == "int":
                    lo, hi = _WEBUI_INT_RANGE.get(key, (0, 999999))
                    norm = max(lo, min(hi, int(value)))
                elif kind == "list":
                    if isinstance(value, str):
                        items = re.split(r"[\r\n,，;；]+", value)
                    elif isinstance(value, (list, tuple, set)):
                        items = list(value)
                    else:
                        items = []
                    norm = list(dict.fromkeys(str(x).strip() for x in items if str(x).strip()))
                else:
                    norm = str(value).strip()
                    if key == "groupPermissionMode" and norm not in (
                        "none",
                        "whitelist",
                        "blacklist",
                        "disabled",
                    ):
                        errors.append(
                            {
                                "key": key,
                                "reason": "群聊权限模式只能是 none/whitelist/blacklist/disabled",
                            }
                        )
                        continue
                    if key == "questionSource" and norm not in ("api", "local", "auto"):
                        errors.append({"key": key, "reason": "题源只能是 api/local/auto"})
                        continue
                    if key == "penaltyMode" and norm not in ("kick", "ban", "none"):
                        errors.append({"key": key, "reason": "惩罚模式只能是 kick/ban/none"})
                        continue
                    if key == "localChiralCount" and norm and not re.fullmatch(
                        r"\d+(?:-\d+)?", norm
                    ):
                        errors.append(
                            {"key": key, "reason": "格式应为 数字 或 区间（如 2 / 2-4），留空为随机"}
                        )
                        continue
                self.settings[key] = norm
                if isinstance(self._config_obj, dict):
                    self._config_obj[key] = norm
                saved.append(key)
            except (TypeError, ValueError):
                errors.append({"key": key, "reason": "类型或取值不合法"})
        # groupPermissionMode 为唯一入口：同步旧 enabled 字段供兼容逻辑使用
        if "groupPermissionMode" in saved:
            enabled_now = self._verification_enabled()
            self.settings["enabled"] = enabled_now
            if isinstance(self._config_obj, dict):
                self._config_obj["enabled"] = enabled_now
        # 权限模式/白黑名单变化后，立即取消新策略不允许的会话，
        # 避免继续触发提醒、超时或失败惩罚。
        if any(k in saved for k in ("groupPermissionMode", "groupList")):
            await self._cancel_disallowed_sessions()

        # 持久化回 AstrBot 插件配置（下次重启生效一致）
        save_ok = False
        if saved and hasattr(self._config_obj, "save_config"):
            try:
                self._config_obj.save_config()
                save_ok = True
            except Exception as e:
                logger.warning("配置写回失败：%s", e)
        if saved:
            logger.info("WebUI 更新配置：%s（持久化=%s）", ",".join(saved), save_ok)
        return json_response({"saved": saved, "errors": errors, "persisted": save_ok})

    async def _api_session_cancel(self):
        """取消指定进行中的验证会话（POST；不写记录、不踢人）。"""
        payload = await _web_request.json(default={}) if _web_request else {}
        group_id = str(payload.get("group_id", "")).strip()
        user_id = str(payload.get("user_id", "")).strip()
        if not group_id or not user_id:
            return (
                error_response("缺少 group_id 或 user_id", status_code=400)
                if error_response
                else {"status": "error", "message": "缺少 group_id 或 user_id"}
            )
        ok = self.verifier.cancel_session(group_id, user_id)
        return json_response({"cancelled": ok})

    async def _api_group_config(self):
        """更新群级配置（POST；支持 enabled/hardMode/useCarbonMode/showHint/题源覆盖）。"""
        payload = await _web_request.json(default={}) if _web_request else {}
        group_id = self._umo_group_id(str(payload.get("group_id", "")).strip())
        if not group_id:
            return (
                error_response("缺少 group_id", status_code=400)
                if error_response
                else {"status": "error", "message": "缺少 group_id"}
            )
        cfg = self.storage.get_group_config(group_id)
        changed = []
        for key in ("enabled", "hardMode", "useCarbonMode", "showHint"):
            if key in payload:
                cfg[key] = bool(payload[key])
                changed.append(key)
        # 题源与 API 地址：留空 / default 表示跟随全局
        if "questionSource" in payload:
            source = str(payload.get("questionSource") or "").strip().lower()
            if source in ("default", "global"):
                source = ""
            if source not in ("", "local", "api", "auto"):
                return (
                    error_response(
                        "questionSource 只能是 local/api/auto，或留空跟随全局",
                        status_code=400,
                    )
                    if error_response
                    else {"status": "error", "message": "questionSource 取值不合法"}
                )
            cfg["questionSource"] = source
            changed.append("questionSource")
        if "carbonApiUrl" in payload:
            api_url = str(payload.get("carbonApiUrl") or "").strip()
            if api_url.lower() in ("default", "global"):
                api_url = ""
            if api_url and not api_url.startswith(("http://", "https://")):
                return (
                    error_response("carbonApiUrl 需以 http:// 或 https:// 开头", status_code=400)
                    if error_response
                    else {"status": "error", "message": "carbonApiUrl 格式不合法"}
                )
            cfg["carbonApiUrl"] = api_url
            changed.append("carbonApiUrl")
        self.storage.set_group_config(group_id, cfg)
        cancelled = 0
        if "enabled" in payload and not cfg.get("enabled", True):
            cancelled = await self._cancel_group_sessions(group_id)
        return json_response(
            {"group_id": group_id, "changed": changed, "cancelled_sessions": cancelled}
        )

    async def _api_env(self):
        """运行环境检查（GET；rdkit/pillow/aiohttp 可用性与本地题源状态）。"""
        return json_response(env_check.check_environment())

    async def _api_env_install(self):
        """一键安装本地题源依赖（POST；仅限 rdkit/pillow/aiohttp 白名单）。"""
        payload = await _web_request.json(default={}) if _web_request else {}
        if not isinstance(payload, dict):
            payload = {}
        packages = payload.get("packages")
        if not isinstance(packages, list) or not packages:
            packages = ["rdkit", "pillow"]
        force = bool(payload.get("force", False))
        result = await env_check.install_packages(packages, force=force)
        if result.get("ok"):
            logger.info("[chiral] WebUI 快捷安装依赖成功：%s", ",".join(result["installed"]))
        else:
            logger.warning("[chiral] WebUI 快捷安装依赖失败：%s", result.get("output", ""))
        env_now = env_check.check_environment()
        return json_response({**result, "env": env_now})

    # ================= 消息监听（入群事件 + 答案拦截） =================

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_message(self, event: AstrMessageEvent):
        """群消息监听：处理入群通知（发起验证）与验证答案。"""
        if not self._verification_enabled():
            return

        # 先从事件对象读取群 ID；部分适配器的通知事件只在 raw_message 中提供群 ID，
        # 因此在全局权限门槛前同时检查两处，确保黑名单群不会收到任何插件回复。
        raw = getattr(event.message_obj, "raw_message", None)
        scope_group_id = self._resolve_group_id(event) or str(
            self._raw_field(raw, "group_id") or ""
        )
        if scope_group_id:
            if not self._group_permission_allowed(
                scope_group_id, str(getattr(event, "unified_msg_origin", "") or "")
            ):
                return
            if not self.storage.get_group_config(scope_group_id).get("enabled", True):
                return

        # 1) 入群/退群通知
        notice_type = self._raw_field(raw, "notice_type")
        if notice_type == "group_increase":
            async for _ in self._handle_member_join(event, raw):
                yield _
            return
        if notice_type == "group_decrease":
            text = str(self.settings.get("memberLeftText", "")).strip()
            if text and self._raw_field(raw, "sub_type") == "leave":
                yield event.plain_result(text)
            return

        # 2) 验证答案拦截
        text = (event.message_str or "").strip()
        if not text or _COMMAND_GUARD_RE.match(text):
            return
        if not _ANSWER_RE.match(text):
            return

        group_id = self._resolve_group_id(event)
        user_id = str(event.get_sender_id() or "")
        if not group_id or not user_id:
            return
        group_cfg = self.storage.get_group_config(group_id)
        if not group_cfg.get("enabled", True) or not self._group_permission_allowed(
            group_id, str(getattr(event, "unified_msg_origin", "") or "")
        ):
            return

        session = self.verifier.get_session(group_id, user_id)
        if session is None:
            return

        is_test = bool(getattr(session, "is_test", False))
        # 测试模式下提前捕获正确答案，答完后向管理员公布
        test_answer = session.answer if is_test else None

        result = self.verifier.check_answer(group_id, user_id, text)
        if result is None:
            return

        # 按配置撤回错误回答（测试模式不撤回管理员的消息）
        if not result.correct and not is_test and self.settings.get(
            "recallWrongAnswer", True
        ):
            await self._recall_event_message(event)

        if result.passed or result.failed:
            # 成功后撤回题目与点选反馈消息（快照须在发送最终结果前取）
            recall_ids = (
                list(getattr(session, "sent_message_ids", []) or [])
                if result.passed
                else []
            )
            if is_test:
                yield event.plain_result(
                    self._format_test_result(result, test_answer, session)
                )
            else:
                yield event.plain_result(result.message)
                if result.failed:
                    ok = await self._apply_penalty(session)
                    if not ok:
                        logger.warning(
                            "验证失败惩罚未成功：group=%s user=%s", group_id, user_id
                        )
            if result.passed:
                await self._recall_session_messages(session, recall_ids)
                await self._unmute_session_user(session)
        else:
            yield event.plain_result(result.message)

        # 拦截事件，避免答案再进入 LLM 等后续管线
        event.stop_event()

    # ---------- 入群处理 ----------

    async def _handle_member_join(self, event: AstrMessageEvent, raw):
        group_id = self._raw_field(raw, "group_id") or self._resolve_group_id(event)
        user_id = self._raw_field(raw, "user_id")
        if not group_id or not user_id:
            return
        event_umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not self._group_permission_allowed(str(group_id), event_umo):
            logger.debug("[chiral] 群 %s 不在全局群聊权限范围内，跳过入群验证", group_id)
            return

        # 机器人自己入群不验证
        try:
            self_id = str(event.get_self_id() or "")
            if self_id and str(user_id) == self_id:
                return
        except Exception:
            pass

        user_id = str(user_id)
        group_cfg = self.storage.get_group_config(str(group_id))
        if not group_cfg.get("enabled", True):
            return

        # 主人账号绕过
        if self._is_master(event.get_platform_name() or "", user_id):
            self.storage.add_record(
                {
                    "group_id": str(group_id),
                    "user_id": user_id,
                    "platform": event.get_platform_name() or "",
                    "type": "-",
                    "attempts": 0,
                    "status": "bypassed",
                    "created_at": time.time(),
                }
            )
            yield event.plain_result(
                f"@{user_id} "
                + str(self.settings.get("bypassText", "已绕过验证，欢迎加入本群~"))
            )
            return

        bot = getattr(event, "bot", None)
        session = await self.verifier.start_verify(
            group_id=str(group_id),
            user_id=user_id,
            umo=event.unified_msg_origin,
            platform=event.get_platform_name() or "",
            group_config=group_cfg,
            bot_ref=bot,
        )

        # 验证期间禁言（通过后解除；测试会话不禁言）
        # 禁言失败通常意味着机器人不是群管理员 → 向群内提示一次（按群冷却）
        if not getattr(session, "is_test", False):
            muted = await self._mute_session_user(
                session, int(self.settings.get("verifyTimeout", 120))
            )
            if muted is False:
                await self._notify_missing_permission(session, "验证期间禁言未生效")

        try:
            if session.verify_type == VERIFY_CARBON:
                chains = await self._build_carbon_question_messages(session)
                async for res in self._send_question_chains(
                    event, chains, session.platform, session=session
                ):
                    yield res
            else:
                expr = self.verifier.get_math_expr(session)
                prompt = str(self.settings.get("mathPrompt", "")).format(
                    timeout=int(self.settings.get("verifyTimeout", 120)),
                    expression=expr or "? ? ?",
                )
                chain = self._mention_chain(
                    user_id, event.get_platform_name() or ""
                )
                chain.append(
                    Comp.Plain(
                        "\n"
                        + str(self.settings.get("welcomeText", "欢迎加入本群，本群已开启验证"))
                        + "\n"
                        + prompt
                    )
                )
                async for res in self._send_question_chains(
                    event, [chain], event.get_platform_name() or ""
                ):
                    yield res
        except Exception as e:
            logger.error("发送验证题目失败：%s", e)

    async def _build_carbon_question_messages(
        self, session, head: str = ""
    ) -> List[List]:
        """组装手性碳验证题的消息列表（通常为 1 条消息链）。

        QQ 官方平台常驻 Markdown 嵌图模式：题目图片先上传到平台素材管理，
        得到 qqbot-media:// 引用后嵌入 markdown 文本，与 @（markdown 标签）、
        按钮键盘一起以 msg_type=2 单条发送
        （2026/04 起自定义 Markdown 已对所有机器人开放）。
        素材上传失败时降级：文字（含 @）+ 按钮一条、图片单独一条。
        其他平台保持 图片+文字+按钮 单条消息。
        """
        timeout_s = int(self.settings.get("verifyTimeout", 120))
        mode_hint = (
            "全部含有手性碳的区域"
            if session.hard_mode
            else "其中任意一块包含手性碳的区域"
        )
        action_rows = self._build_region_action_rows(session)
        if action_rows:
            mode_hint += "，点击下方区域按钮选区（再点一次取消），选好后点【✅ 提交】"
        prompt = str(self.settings.get("carbonPrompt", "")).format(
            timeout=timeout_s,
            modeHint=mode_hint,
            regionCount=session.region_count,
        )
        if action_rows:
            # 有点选按钮时不再提示文字作答方式
            prompt = "\n".join(
                ln
                for ln in prompt.splitlines()
                if not ln.strip().startswith("回答时")
            ).strip()

        # 尝试次数（已用/总数，如 1/3 次），随提示一起放图片下方
        _used = getattr(session, "attempts", None)
        _total = getattr(session, "max_attempts", None)
        if isinstance(_used, int) and isinstance(_total, int) and _total > 0:
            prompt += f"\n尝试次数：{min(_used, _total)}/{_total} 次"

        # 欢迎语（正式验证首行，@之后；测试模式使用自带头部）
        if not head and not getattr(session, "is_test", False):
            head = str(self.settings.get("welcomeText", "欢迎加入本群，本群已开启验证"))

        image_ok = bool(session.image_path and os.path.exists(session.image_path))
        if not image_ok:
            prompt = "（题目图片加载失败，仍可尝试作答）\n" + prompt
        mention = self._mention_chain(session.user_id, session.platform)
        is_qq_official = self._platform_supports_buttons(
            str(getattr(session, "platform", "") or "")
        )
        # Markdown 嵌图模式常驻开启（QQ 官方平台）
        use_md = is_qq_official

        # QQ 官方：Markdown 嵌图 + @ + 按钮键盘，单条消息（msg_type=2）
        if use_md:
            media_url = None
            if image_ok:
                bot = getattr(session, "bot_ref", None)
                if bot is not None:
                    media_url = await upload_material_image(bot, session.image_path)
            if media_url:
                logger.info(
                    "[chiral] QQ官方题目消息：markdown嵌图单条（素材引用=%s…）",
                    str(media_url)[:40],
                )
                try:
                    w = max(80, int(self.settings.get("markdownImageWidth", 340)))
                    h = max(80, int(self.settings.get("markdownImageHeight", 340)))
                except (TypeError, ValueError):
                    w = h = 340
                # 图片在上，提示与尝试次数在图片下方
                body = f"![验证图 #{w}px #{h}px]({media_url})\n" + prompt
                chain = mention + [Comp.Plain(head + "\n" + body)]
                chain.extend(action_rows)
                return [chain]
            # 素材上传失败：降级为 图片单条 + 文字(@)按钮单条，保证题目图片可见
            logger.warning(
                "[chiral] QQ官方素材上传失败，降级：图片单条 + markdown文字/按钮单条"
            )
            messages: List[List] = []
            if image_ok:
                messages.append([Comp.Image.fromFileSystem(session.image_path)])
            second = mention + [Comp.Plain(head + "\n" + prompt)]
            second.extend(action_rows)
            messages.append(second)
            return messages

        # 非 markdown 模式（其他平台）：图片 + 文字 + 按钮 单条消息
        messages: List[List] = []
        # 单条消息：图片 + 文字 + 按钮（QQ 官方平台按钮会被忽略，降级路径）
        chain = mention + [Comp.Plain(head)]
        if image_ok:
            chain.append(Comp.Image.fromFileSystem(session.image_path))
        chain.append(Comp.Plain("\n" + prompt))
        chain.extend(action_rows)
        messages.append(chain)
        return messages

    # ---------- 发送辅助：QQ 官方 markdown 标记 + 逐条异常隔离 ----------

    _MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")  # markdown 嵌图语法

    def _plain_fallback_text(self, chain) -> str:
        """从消息链提取纯文本（At 转为官方标签、剔除嵌图语法），发送失败兜底用。"""
        parts = []
        for comp in chain:
            if isinstance(comp, Comp.Plain):
                parts.append(getattr(comp, "text", "") or "")
            elif isinstance(comp, Comp.At):
                qq = str(getattr(comp, "qq", "") or "")
                parts.append(f'<qqbot-at-user id="{qq}" />' if qq else "")
        return self._MD_IMAGE_RE.sub("", "".join(parts)).strip()

    @staticmethod
    def _qq_button_style(style) -> int:
        """把按钮样式映射为 QQ 官方键盘的 render_data.style。"""
        normalized = str(getattr(style, "value", style)).lower()
        if normalized in ("3", "primary"):
            return 3
        if normalized in ("1", "success"):
            return 1
        return 0

    @staticmethod
    def _qq_encode_callback(action_id: str, data) -> str:
        """编码 QQ 原生键盘的按钮回调数据。

        优先复用 AstrBot 的回调令牌注册表（与便携 Button 下发格式一致）；
        离线/旧版本环境不可用时回退为 JSON 字符串，插件点击处理兼容解析。
        """
        try:
            from astrbot.core.platform.button_interaction import (
                encode_button_callback,
            )

            return encode_button_callback(action_id, data)
        except Exception:
            return json.dumps(
                data if data is not None else {},
                ensure_ascii=False,
                separators=(",", ":"),
            )

    def _build_qq_native_keyboard(self, action_rows, user_id: str):
        """构造 QQ 官方原生键盘，按钮仅允许被验证成员本人点击。

        action.permission 使用 QQ 原生字段：
        type=0（指定用户可操作）+ specify_user_ids=[成员 openid]。
        """
        rows = []
        for row in action_rows or []:
            buttons = []
            for button in getattr(row, "buttons", None) or []:
                action = getattr(button, "action", None)
                if action is None:
                    continue
                if (
                    str(getattr(action, "type", "") or "").lower() == "callback"
                    or hasattr(action, "data")
                ):
                    action_type = 1
                    action_data = self._qq_encode_callback(
                        str(getattr(button, "id", "") or ""),
                        getattr(action, "data", None),
                    )
                else:
                    action_type = 0
                    action_data = str(getattr(action, "url", "") or "")
                label = str(getattr(button, "label", "") or "")
                buttons.append(
                    {
                        "id": str(getattr(button, "id", "") or ""),
                        "render_data": {
                            "label": label,
                            "visited_label": label,
                            "style": self._qq_button_style(
                                getattr(button, "style", None)
                            ),
                        },
                        "action": {
                            "type": action_type,
                            "permission": {
                                "type": 0,
                                "specify_user_ids": [str(user_id)],
                            },
                            "data": action_data,
                            "unsupport_tips": "请更新 QQ 客户端后点击按钮",
                        },
                    }
                )
            if buttons:
                rows.append({"buttons": buttons})
        if not rows or len(rows) > 5:
            return None
        if any(len(row["buttons"]) > 5 for row in rows):
            return None
        return {"content": {"rows": rows}}

    @staticmethod
    def _qq_markdown_text(chain) -> str:
        """提取 QQ Markdown 正文（保留嵌图语法，@ 转为官方标签）。"""
        parts = []
        for comp in chain or []:
            if isinstance(comp, Comp.Plain):
                parts.append(getattr(comp, "text", "") or "")
            elif isinstance(comp, Comp.At):
                qq = str(getattr(comp, "qq", "") or "")
                parts.append(f'<qqbot-at-user id="{qq}" />' if qq else "")
        return "".join(parts).strip()

    @staticmethod
    def _qq_reply_target(event) -> dict:
        """获取 QQ 官方被动回复目标：互动事件用 event_id，其余用 msg_id。"""
        msg_obj = getattr(event, "message_obj", None)
        raw = getattr(msg_obj, "raw_message", None)
        event_id = getattr(raw, "event_id", None) if raw is not None else None
        if event_id:
            return {"event_id": str(event_id)}
        msg_id = getattr(msg_obj, "message_id", "") or ""
        return {"msg_id": str(msg_id)} if msg_id else {}

    async def _send_qq_native_question(self, event, session, chain, action_rows) -> str:
        """发送带 QQ 原生权限键盘的题目消息，返回消息 ID（失败返回空串）。"""
        text = self._qq_markdown_text(chain)
        if not text:
            return ""
        keyboard = self._build_qq_native_keyboard(
            action_rows, str(getattr(session, "user_id", "") or "")
        )
        if not keyboard:
            return ""
        target = self._qq_reply_target(event)
        bot = getattr(session, "bot_ref", None) or getattr(event, "bot", None)
        return await send_group_markdown_keyboard(
            bot,
            str(getattr(session, "group_id", "") or ""),
            text,
            keyboard,
            msg_id=target.get("msg_id", ""),
            event_id=target.get("event_id", ""),
        )

    async def _send_question_chains(self, event, chains, platform: str = "", session=None):
        """逐条发送题目消息链。

        - QQ 官方平台显式标记 use_markdown(True)，确保适配器走 msg_type=2
          （markdown 渲染 @ 与嵌图、按钮键盘生效）
        - QQ 官方平台带按钮的题目走原生键盘直发，使用 permission.type=0
          + specify_user_ids 限制仅被验证成员可点击；失败时回退到便携组件发送
        - 单条发送失败不中断其余条目（此前一条抛异常会吞掉后面的消息）
        - 失败条目自动降级为纯文本（use_markdown(False) → msg_type=0）重发一次
        - 传入 session 时挂接消息 ID 捕获（验证成功后撤回题目用）
        """
        is_qq = self._platform_supports_buttons(str(platform or ""))
        if is_qq and session is not None:
            self._attach_send_capture(event, session)
        for i, chain in enumerate(chains):
            if is_qq and session is not None:
                action_rows = [
                    c for c in chain if isinstance(c, Comp.ActionRow)
                ]
                if action_rows:
                    sent_id = await self._send_qq_native_question(
                        event, session, chain, action_rows
                    )
                    if sent_id:
                        try:
                            session.sent_message_ids.append(str(sent_id))
                        except Exception:
                            pass
                        continue
                    logger.warning(
                        "[chiral] QQ 原生键盘消息发送失败，回退为便携按钮组件"
                    )
            res = event.chain_result(chain)
            if is_qq:
                try:
                    res.use_markdown(True)
                except Exception:
                    pass
            try:
                yield res
                continue
            except Exception as e:
                logger.error(
                    "[chiral] 第 %d/%d 条题目消息发送失败：%s", i + 1, len(chains), e
                )
            text = self._plain_fallback_text(chain)
            if not text:
                continue
            try:
                fb = event.chain_result([Comp.Plain(text)])
                if is_qq:
                    try:
                        fb.use_markdown(False)  # 强制 content 模式（msg_type=0）
                    except Exception:
                        pass
                logger.warning("[chiral] 已降级为纯文本重发第 %d 条", i + 1)
                yield fb
            except Exception as e2:
                logger.error("[chiral] 纯文本兜底发送也失败：%s", e2)

    # ================= 指令组 /chiral =================

    @filter.command_group("chiral", alias={"手性碳"})
    def chiral(self):
        """手性碳验证指令组（/chiral <子指令>，别名：手性碳）。"""

    @chiral.command("help")
    async def chiral_help(self, event: AstrMessageEvent):
        """查看手性碳验证插件帮助。"""
        yield event.plain_result(self._help_text())

    @chiral.command("enable")
    async def chiral_enable(self, event: AstrMessageEvent):
        """开启本群入群验证（需群管理员）。"""
        ok, msg = await self._require_group_admin(event)
        if not ok:
            yield event.plain_result(msg)
            return
        group_id = self._resolve_group_id(event)
        cfg = self.storage.get_group_config(group_id)
        cfg["enabled"] = True
        self.storage.set_group_config(group_id, cfg)

        # 开启了需要管理员权限的功能，但机器人只是普通成员 → 顺手提示一次
        tip = "✅ 已开启本群入群验证。"
        if not self._group_permission_allowed(
            group_id, str(getattr(event, "unified_msg_origin", "") or "")
        ):
            tip += "\n⚠️ 但本群不在当前全局群聊权限范围内，验证不会触发；请调整白/黑名单设置。"
        role = await self._bot_group_role(
            getattr(event, "bot", None), group_id, str(event.get_self_id() or "")
        )
        feats = self._admin_required_features()
        if feats and role == "member":
            self._perm_warn_at[group_id] = time.time()
            tip += (
                "\n⚠️ 机器人还不是本群管理员，以下功能将无法生效：\n"
                f"· {'、'.join(feats)}\n"
                "请把机器人设为群管理员，或在控制台关闭以上功能。"
            )
        yield event.plain_result(tip)

    @chiral.command("disable")
    async def chiral_disable(self, event: AstrMessageEvent):
        """关闭本群入群验证（需群管理员）。"""
        ok, msg = await self._require_group_admin(event)
        if not ok:
            yield event.plain_result(msg)
            return
        group_id = self._resolve_group_id(event)
        cfg = self.storage.get_group_config(group_id)
        cfg["enabled"] = False
        self.storage.set_group_config(group_id, cfg)
        cancelled = await self._cancel_group_sessions(group_id)
        suffix = f"已取消 {cancelled} 个进行中的会话。" if cancelled else ""
        yield event.plain_result("✅ 已关闭本群入群验证。" + suffix)

    @chiral.command("mode")
    async def chiral_mode(self, event: AstrMessageEvent, mode: str = ""):
        """切换验证模式：chiral mode carbon / math（需群管理员）。"""
        ok, msg = await self._require_group_admin(event)
        if not ok:
            yield event.plain_result(msg)
            return
        mode = mode.strip().lower()
        if mode not in ("carbon", "math"):
            yield event.plain_result(
                "用法：chiral mode carbon（手性碳）/ chiral mode math（数字）"
            )
            return
        group_id = self._resolve_group_id(event)
        cfg = self.storage.get_group_config(group_id)
        cfg["useCarbonMode"] = mode == "carbon"
        self.storage.set_group_config(group_id, cfg)
        yield event.plain_result(f"✅ 验证模式已切换为 {mode}。")

    @chiral.command("hard")
    async def chiral_hard(self, event: AstrMessageEvent, flag: str = ""):
        """设置困难模式：chiral hard true/false（需群管理员）。"""
        ok, msg = await self._require_group_admin(event)
        if not ok:
            yield event.plain_result(msg)
            return
        value = flag.strip().lower()
        if value not in ("true", "false", "on", "off", "1", "0"):
            yield event.plain_result("用法：chiral hard true / false")
            return
        group_id = self._resolve_group_id(event)
        cfg = self.storage.get_group_config(group_id)
        cfg["hardMode"] = value in ("true", "on", "1")
        self.storage.set_group_config(group_id, cfg)
        yield event.plain_result(
            f"✅ 困难模式已{'开启' if cfg['hardMode'] else '关闭'}"
            f"（需答出全部手性碳区域）。"
        )

    @chiral.command("hint")
    async def chiral_hint(self, event: AstrMessageEvent, flag: str = ""):
        """设置是否向 API 请求提示：chiral hint true/false（需群管理员）。"""
        ok, msg = await self._require_group_admin(event)
        if not ok:
            yield event.plain_result(msg)
            return
        value = flag.strip().lower()
        if value not in ("true", "false", "on", "off", "1", "0"):
            yield event.plain_result("用法：chiral hint true / false")
            return
        group_id = self._resolve_group_id(event)
        cfg = self.storage.get_group_config(group_id)
        cfg["showHint"] = value in ("true", "on", "1")
        self.storage.set_group_config(group_id, cfg)
        yield event.plain_result("✅ 已更新提示设置。")

    @chiral.command("source")
    async def chiral_source(self, event: AstrMessageEvent, value: str = ""):
        """查看/设置本群题源：chiral source local|api|auto|default。

        不带参数时查看当前生效题源；default 表示跟随全局配置（需群管理员）。
        """
        group_id = self._resolve_group_id(event)
        if not group_id:
            yield event.plain_result("请在群聊中使用该指令。")
            return

        cfg = self.storage.get_group_config(group_id)
        value = value.strip().lower()

        if not value:
            override = str(cfg.get("questionSource", "") or "")
            effective = override or str(self.settings.get("questionSource", "local") or "local")
            scope = "本群独立设置" if override else "跟随全局"
            api_url = str(
                cfg.get("carbonApiUrl") or self.settings.get("carbonApiUrl", "") or ""
            ).strip()
            yield event.plain_result(
                "🧬 本群题源配置\n"
                f"· 当前题源：{effective}（{scope}）\n"
                f"· 远程 API：{api_url or '未配置（仅本地生成）'}\n"
                "· 可选：local 本地 / auto 远程优先 / api 仅远程\n"
                "· 设置：chiral source local|auto|api；chiral source default 跟随全局"
            )
            return

        ok, msg = await self._require_group_admin(event)
        if not ok:
            yield event.plain_result(msg)
            return
        if value not in ("local", "api", "auto", "default", "global"):
            yield event.plain_result(
                "用法：chiral source local|auto|api；chiral source default（跟随全局）"
            )
            return

        if value in ("default", "global"):
            cfg["questionSource"] = ""
            tip = "✅ 已恢复为跟随全局题源。"
        else:
            cfg["questionSource"] = value
            tip = f"✅ 本群题源已设为 {value}。"
            if value in ("api", "auto"):
                api_url = str(
                    cfg.get("carbonApiUrl") or self.settings.get("carbonApiUrl", "") or ""
                ).strip()
                if not api_url:
                    tip += "\n⚠️ 尚未配置 API 地址，实际会使用本地题源（chiral api <url> 可设置）。"
        self.storage.set_group_config(group_id, cfg)
        yield event.plain_result(tip)

    @chiral.command("api")
    async def chiral_api(self, event: AstrMessageEvent, url: str = ""):
        """查看/设置本群远程 API 地址：chiral api <url> / chiral api default。

        默认不启用远程 API；default 表示跟随全局配置（需群管理员）。
        """
        group_id = self._resolve_group_id(event)
        if not group_id:
            yield event.plain_result("请在群聊中使用该指令。")
            return

        cfg = self.storage.get_group_config(group_id)
        url = url.strip()

        if not url:
            override = str(cfg.get("carbonApiUrl", "") or "")
            effective = override or str(self.settings.get("carbonApiUrl", "") or "")
            scope = "本群独立设置" if override else "跟随全局"
            yield event.plain_result(
                "🌐 本群 API 配置\n"
                f"· 当前地址：{effective or '未配置（仅本地生成）'}（{scope}）\n"
                "· 设置：chiral api https://example.com；chiral api default 跟随全局"
            )
            return

        ok, msg = await self._require_group_admin(event)
        if not ok:
            yield event.plain_result(msg)
            return
        if url.lower() in ("default", "global"):
            cfg["carbonApiUrl"] = ""
            tip = "✅ 已恢复为跟随全局 API 地址。"
        else:
            if not url.startswith(("http://", "https://")):
                yield event.plain_result("API 地址需以 http:// 或 https:// 开头。")
                return
            cfg["carbonApiUrl"] = url
            tip = "✅ 本群 API 地址已更新。"
            if not cfg.get("questionSource"):
                tip += "\n提示：本群题源跟随全局；如需走远程请设置 chiral source api 或 auto。"
        self.storage.set_group_config(group_id, cfg)
        yield event.plain_result(tip)

    @chiral.command("stats")
    async def chiral_stats(self, event: AstrMessageEvent):
        """查看本群验证统计。"""
        group_id = self._resolve_group_id(event)
        if not group_id:
            yield event.plain_result("请在群聊中使用该指令。")
            return
        stats = self.storage.get_group_stats(group_id)
        yield event.plain_result(
            "📊 本群验证统计\n"
            f"· 总计：{stats['total']} 次\n"
            f"· 通过：{stats['passed']} ｜ 失败：{stats['failed']} ｜ 超时：{stats['expired']}\n"
            f"· 绕过：{stats['bypassed']} ｜ 进行中：{stats['pending']}\n"
            f"· 手性碳题：{stats['carbon']} ｜ 数学题：{stats['math']}\n"
            f"· 通过率：{stats['pass_rate']}%\n"
            f"· 当前验证中人数：{self.verifier.active_session_count()}"
        )

    @chiral.command("config")
    async def chiral_config(self, event: AstrMessageEvent):
        """查看本群验证配置。"""
        group_id = self._resolve_group_id(event)
        if not group_id:
            yield event.plain_result("请在群聊中使用该指令。")
            return
        cfg = self.storage.get_group_config(group_id)
        _penalty_mode = self._effective_penalty_mode()
        _penalty_desc = {
            "none": "不处理",
            "kick": "移出群",
            "ban": f"禁言 {self.settings.get('banDays', 30)} 天",
        }.get(_penalty_mode, _penalty_mode)
        _source = str(cfg.get("questionSource", "") or "") or str(
            self.settings.get("questionSource", "local") or "local"
        )
        _source_scope = "本群" if cfg.get("questionSource") else "全局"
        _api_url = str(
            cfg.get("carbonApiUrl") or self.settings.get("carbonApiUrl", "") or ""
        ).strip()
        _role = await self._bot_group_role(
            getattr(event, "bot", None), group_id, str(event.get_self_id() or "")
        )
        _feats = self._admin_required_features()
        _role_desc = {
            "owner": "群主",
            "admin": "管理员",
            "member": "普通成员" + ("（禁言/移除将无法生效）" if _feats else ""),
        }.get(_role, "未知（无法查询）")
        yield event.plain_result(
            "⚙️ 本群验证配置\n"
            f"· 启用验证：{'开' if cfg['enabled'] else '关'}\n"
            f"· 手性碳模式：{'开' if cfg['useCarbonMode'] else '关'}\n"
            f"· 困难模式：{'开' if cfg['hardMode'] else '关'}\n"
            f"· 显示提示：{'开' if cfg['showHint'] else '关'}\n"
            f"· 题源：{_source}（{_source_scope}）\n"
            f"· 远程 API：{_api_url or '未配置'}\n"
            f"· 验证超时：{self.settings.get('verifyTimeout')} 秒\n"
            f"· 最大尝试：{self.settings.get('maxAttempts')} 次\n"
            f"· 失败惩罚：{_penalty_desc}\n"
            f"· 机器人权限：{_role_desc}"
        )

    @chiral.command("bypass")
    async def chiral_bypass(self, event: AstrMessageEvent):
        """绕过指定用户的验证：chiral bypass @用户（需群管理员）。"""
        ok, msg = await self._require_group_admin(event)
        if not ok:
            yield event.plain_result(msg)
            return
        target = self._resolve_at_target(event)
        if not target:
            yield event.plain_result("用法：chiral bypass @用户")
            return
        group_id = self._resolve_group_id(event)
        bypassed_session = self.verifier.get_session(group_id, target)
        await self.verifier.bypass(group_id, target)
        if bypassed_session is not None:
            await self._unmute_session_user(bypassed_session)
        yield event.plain_result(
            f"@{target} "
            + str(self.settings.get("bypassText", "已绕过验证，欢迎加入本群~"))
        )

    @chiral.command("reverify")
    async def chiral_reverify(self, event: AstrMessageEvent):
        """对指定用户重新发起验证：chiral reverify @用户（需群管理员）。"""
        ok, msg = await self._require_group_admin(event)
        if not ok:
            yield event.plain_result(msg)
            return
        target = self._resolve_at_target(event)
        if not target:
            yield event.plain_result("用法：chiral reverify @用户")
            return
        group_id = self._resolve_group_id(event)
        cfg = self.storage.get_group_config(group_id)
        if not cfg.get("enabled", True) or not self._group_permission_allowed(
            group_id, str(getattr(event, "unified_msg_origin", "") or "")
        ):
            yield event.plain_result("本群未启用验证，或不在全局群聊权限范围内。")
            return
        record = self.storage.find_last_record(
            group_id, target, [STATUS_FAILED, STATUS_EXPIRED]
        )
        if record is None:
            yield event.plain_result("该用户没有失败/超时的验证记录。")
            return

        session = await self.verifier.start_verify(
            group_id=group_id,
            user_id=target,
            umo=event.unified_msg_origin,
            platform=event.get_platform_name() or "",
            group_config=cfg,
            bot_ref=getattr(event, "bot", None),
        )
        # 验证期间禁言（通过后解除；测试会话不禁言）
        if not getattr(session, "is_test", False):
            muted = await self._mute_session_user(
                session, int(self.settings.get("verifyTimeout", 120))
            )
            if muted is False:
                await self._notify_missing_permission(session, "验证期间禁言未生效")
        if session.verify_type == VERIFY_CARBON:
            chains = await self._build_carbon_question_messages(session)
            async for res in self._send_question_chains(
                event, chains, session.platform, session=session
            ):
                yield res
        else:
            expr = self.verifier.get_math_expr(session)
            prompt = str(self.settings.get("mathPrompt", "")).format(
                timeout=int(self.settings.get("verifyTimeout", 120)),
                expression=expr or "? ? ?",
            )
            chain = self._mention_chain(target, event.get_platform_name() or "")
            chain.append(Comp.Plain("\n" + prompt))
            async for res in self._send_question_chains(
                event, [chain], event.get_platform_name() or ""
            ):
                yield res

    @chiral.command("test")
    async def chiral_test(self, event: AstrMessageEvent, mode: str = ""):
        """发起一次测试验证（不写统计、不会踢人，需群管理员）：

        chiral test —— 按本群当前配置出题
        chiral test carbon / math —— 指定题目类型
        chiral test cancel —— 取消自己的测试会话
        chiral test answer —— 直接公布当前测试题答案
        """
        ok, msg = await self._require_group_admin(event)
        if not ok:
            yield event.plain_result(msg)
            return
        group_id = self._resolve_group_id(event)
        user_id = str(event.get_sender_id() or "")
        mode = mode.strip().lower()
        cfg = self.storage.get_group_config(group_id)
        if mode not in ("cancel", "answer") and (
            not cfg.get("enabled", True)
            or not self._group_permission_allowed(
                group_id, str(getattr(event, "unified_msg_origin", "") or "")
            )
        ):
            yield event.plain_result("本群未启用验证，或不在全局群聊权限范围内。")
            return

        if mode == "cancel":
            existed = self.verifier.get_session(group_id, user_id) is not None
            if existed:
                # 直接移除会话，不写 bypass 统计（测试会话不产生记录）
                await self.verifier.bypass(group_id, user_id)
                yield event.plain_result("🧪 测试会话已取消。")
            else:
                yield event.plain_result("当前没有进行中的测试会话。")
            return

        session = self.verifier.get_session(group_id, user_id)
        if mode == "answer":
            if session is None or not getattr(session, "is_test", False):
                yield event.plain_result("当前没有进行中的测试会话。")
                return
            yield event.plain_result(
                "🧪 当前测试题答案："
                + self._format_session_answer(session)
            )
            return

        if mode not in ("", "carbon", "math"):
            yield event.plain_result(
                "用法：chiral test [carbon|math|cancel|answer]"
            )
            return

        # 测试会话的题目类型：显式指定优先，否则跟随群配置
        cfg = self.storage.get_group_config(group_id)
        if mode in ("carbon", "math"):
            cfg["useCarbonMode"] = mode == "carbon"

        session = await self.verifier.start_verify(
            group_id=group_id,
            user_id=user_id,
            umo=event.unified_msg_origin,
            platform=event.get_platform_name() or "",
            group_config=cfg,
            bot_ref=getattr(event, "bot", None),
            test_mode=True,
        )

        head = "🧪 【测试模式】不会踢人、不计入统计，答完自动公布答案。\n"
        try:
            if session.verify_type == VERIFY_CARBON:
                chains = await self._build_carbon_question_messages(
                    session, head=head
                )
                async for res in self._send_question_chains(
                    event, chains, session.platform, session=session
                ):
                    yield res
            else:
                expr = self.verifier.get_math_expr(session)
                prompt = str(self.settings.get("mathPrompt", "")).format(
                    timeout=int(self.settings.get("verifyTimeout", 120)),
                    expression=expr or "? ? ?",
                )
                async for res in self._send_question_chains(
                    event,
                    [[Comp.Plain(head + "（API 不可用，已降级为数字题）\n"), Comp.Plain(prompt)]],
                    event.get_platform_name() or "",
                ):
                    yield res
        except Exception as e:
            logger.error("发送测试题目失败：%s", e)

    @chiral.command("smiles")
    async def chiral_smiles(self, event: AstrMessageEvent, smiles: str = ""):
        """离线分析 SMILES 的手性碳（附带功能，需 RDKit）：

        chiral smiles C[C@H](O)C(=O)O
        """
        if not smiles.strip():
            yield event.plain_result(
                "用法：chiral smiles <SMILES>\n例如：chiral smiles C[C@H](O)C(=O)O"
            )
            return
        result = analyze_chirality(smiles.strip())
        yield event.plain_result(self._format_smiles_result(result))

    # ================= 平台交互回调 =================

    @staticmethod
    def _button_sender_id(event, interaction) -> str:
        """尽力从交互事件解析点击者 ID；无法确认时返回空串（保持兼容）。"""
        for obj in (
            interaction,
            getattr(interaction, "resolved", None),
            getattr(getattr(interaction, "data", None), "resolved", None),
        ):
            for attr in (
                "group_member_openid",
                "member_openid",
                "sender_id",
                "sender",
                "user_id",
            ):
                value = getattr(obj, attr, None)
                if value:
                    return str(value)
        try:
            value = event.get_sender_id()
        except Exception:
            value = None
        return str(value) if value else ""

    def _should_notify_button(self, group_id: str, user_id: str, reason: str) -> bool:
        """失效/越权按钮提示节流，避免误点或恶意连点刷屏。"""
        key = (str(group_id), str(user_id), str(reason))
        now = time.monotonic()
        if now - float(self._button_notice_at.get(key, 0)) < 10:
            return False
        self._button_notice_at[key] = now
        return True

    @filter.button_action()
    async def on_button_click(self, event: AstrMessageEvent):
        """处理手性碳区域按钮点击（QQ 官方平台 inline keyboard）。

        按 QQ 官方互动事件（INTERACTION_CREATE, type=11）要求处理按钮回调。
        交互流程（等待期间保持静默，点选不回复中间消息）：
        - 区域按钮：点选 / 再点取消，仅累计已选项，不判定、不消耗次数、不回复
        - 【✅ 提交】：统一判定已选区域（文本作答流程不受影响）
        - 【🔄 重置】：清空已选项（不回复，不动次数）
        - 【🎲 换题】：消耗一次尝试次数并重置倒计时，直接发送新题
        """
        try:
            interaction = event.get_button_interaction()
        except Exception:
            interaction = None
        if interaction is None:
            return

        action_id = str(getattr(interaction, "action_id", "") or "")
        data = getattr(interaction, "data", None)
        if isinstance(data, str) and data.startswith("{"):
            # 原生键盘回退路径：回调数据为 JSON 字符串，这里统一还原为 dict
            try:
                data = json.loads(data)
            except (TypeError, ValueError):
                data = None
        if not isinstance(data, dict) or not action_id.startswith("chiral:"):
            return

        group_id = str(data.get("group_id", ""))
        user_id = str(data.get("user_id", ""))
        if not group_id or not user_id:
            return

        session_for_gate = self.verifier.get_session(group_id, user_id)
        umo_for_gate = str(
            getattr(event, "unified_msg_origin", "")
            or getattr(session_for_gate, "umo", "")
            or ""
        )
        group_cfg = self.storage.get_group_config(group_id)
        if (
            not self._verification_enabled()
            or not group_cfg.get("enabled", True)
            or not self._group_permission_allowed(group_id, umo_for_gate)
        ):
            if session_for_gate is not None and self.verifier.cancel_session(group_id, user_id):
                if not getattr(session_for_gate, "is_test", False):
                    await self._unmute_session_user(session_for_gate)
            event.stop_event()
            return

        # 点击者校验：QQ 官方事件会把按钮点击者写入 sender，
        # 只允许被验证成员本人操作，避免他人点选/提交。
        sender_id = self._button_sender_id(event, interaction)
        if sender_id and sender_id.casefold() != user_id.casefold():
            if self._should_notify_button(group_id, user_id, "sender"):
                yield event.plain_result("只能由正在验证的成员点击这些按钮哦~")
            event.stop_event()
            return

        # 令牌校验：每次换题都会更换令牌，旧消息上的按钮立即失效。
        expected_token = str(getattr(session_for_gate, "button_token", "") or "")
        button_token = str(data.get("token", "") or "")
        if expected_token and button_token != expected_token:
            if self._should_notify_button(group_id, user_id, "token"):
                yield event.plain_result("按钮已失效，请查看最新题目~")
            event.stop_event()
            return

        # 挂接本事件的消息 ID 捕获（点选反馈等，验证成功后统一撤回）
        self._attach_send_capture(event, session_for_gate)

        # 控制按钮：换题 / 重置已选项 / 提交答案
        # （提交触发判定；重置/换题不影响倒计时与次数）
        if action_id.startswith("chiral:ctrl:"):
            action = str(data.get("action", ""))
            if action == "submit":
                session = self.verifier.get_session(group_id, user_id)
                if session is None:
                    yield event.plain_result("该验证已结束啦~")
                    event.stop_event()
                    return
                selections = getattr(session, "button_selections", [])
                if not isinstance(selections, list) or not selections:
                    yield event.plain_result(
                        "还没有选择任何区域哦~\n请先点击图片中的手性碳所在区域按钮，"
                        "全部选好后点【✅ 提交】"
                    )
                    event.stop_event()
                    return
                is_test = bool(getattr(session, "is_test", False))
                test_answer = session.answer if is_test else None
                result = self.verifier.check_answer(
                    group_id, user_id, ",".join(selections)
                )
                if result is None:
                    event.stop_event()
                    return
                # 成功后撤回题目与点选反馈（快照须在发送最终结果前取）
                recall_ids = (
                    list(getattr(session, "sent_message_ids", []) or [])
                    if result.passed
                    else []
                )
                yield event.plain_result(
                    await self._check_result_text(
                        result, is_test, test_answer, session, group_id, user_id
                    )
                )
                if result.passed:
                    await self._recall_session_messages(session, recall_ids)
                    await self._unmute_session_user(session)
                event.stop_event()
                return
            if action == "reset":
                session = self.verifier.get_session(group_id, user_id)
                if session is None:
                    yield event.plain_result("该验证已结束啦~")
                    event.stop_event()
                    return
                try:
                    session.button_selections = []
                except AttributeError:  # pragma: no cover
                    pass
                # 等待期间保持静默：重置不回复（倒计时不变）
                event.stop_event()
                return
            if action == "renew":
                session = self.verifier.get_session(group_id, user_id)
                if session is None:
                    yield event.plain_result("该验证已结束啦~")
                    event.stop_event()
                    return
                # 换题：消耗一次尝试次数并重置倒计时（按钮回应无时间限制，
                # 新题目消息本身就是反馈，不发中间提示）
                result = await self.verifier.renew_question(group_id, user_id)
                if result is None:
                    yield event.plain_result("换题失败，请稍后再试~")
                elif result.failed:
                    # 尝试次数用尽：按失败流程处理（惩罚由下方执行）
                    if bool(getattr(session, "is_test", False)):
                        yield event.plain_result(
                            "🧪 尝试次数已用完，测试会话结束（不会踢人）。"
                        )
                    else:
                        yield event.plain_result(result.message)
                        ok = await self._apply_penalty(session)
                        if not ok:
                            logger.warning(
                                "换题次数用尽惩罚未成功：group=%s user=%s",
                                group_id,
                                user_id,
                            )
                else:
                    chains = await self._build_carbon_question_messages(session)
                    async for res in self._send_question_chains(
                        event,
                        chains,
                        str(getattr(session, "platform", "") or ""),
                        session=session,
                    ):
                        yield res
                event.stop_event()
                return
            return

        if not action_id.startswith("chiral:answer:"):
            return
        code = str(data.get("code", "")).strip().upper()
        if not code:
            return

        session = self.verifier.get_session(group_id, user_id)
        if session is None:
            yield event.plain_result("该验证已结束啦~")
            event.stop_event()
            return

        # 区域按钮：点选 / 再点取消（不判定、不消耗次数、不回复），
        # 等待期间保持静默，由【✅ 提交】统一判定
        selections: List[str] = getattr(session, "button_selections", [])
        if not isinstance(selections, list):
            selections = []
        if code in selections:
            selections.remove(code)
        else:
            selections.append(code)
        session.button_selections = selections  # type: ignore[attr-defined]

        event.stop_event()

    async def _check_result_text(
        self, result, is_test: bool, test_answer, session, group_id: str, user_id: str
    ) -> str:
        """把判定结果转换为回复文本（必要时执行踢人）。"""
        if is_test:
            return self._format_test_result(result, test_answer, session)
        if result.failed:
            ok = await self._apply_penalty(session)
            if not ok:
                logger.warning(
                    "验证失败惩罚未成功：group=%s user=%s", group_id, user_id
                )
        return result.message

    async def _send_text_to_session(self, session, text: str) -> None:
        """主动向验证会话所在群发送纯文本（超时提醒/超时通知等场景）。"""
        chain = MessageChain().message(text)
        await self.context.send_message(session.umo, chain)

    def _effective_penalty_mode(self) -> str:
        """解析当前惩罚模式（兼容旧配置 kickOnFail）。"""
        mode = str(self.settings.get("penaltyMode", "") or "").strip().lower()
        if mode in ("none", "kick", "ban"):
            return mode
        # 旧配置兼容：未设置 penaltyMode 时按 kickOnFail 映射
        if "penaltyMode" not in self.settings and self.settings.get("kickOnFail") is False:
            return "none"
        return str(DEFAULT_SETTINGS["penaltyMode"])

    def _admin_required_features(self) -> List[str]:
        """当前配置下需要机器人具备群管理员身份的功能列表（用于权限提示）。"""
        feats: List[str] = []
        if self.settings.get("muteDuringVerify", True):
            feats.append("验证期间禁言")
        mode = self._effective_penalty_mode()
        if mode == "kick":
            feats.append("失败后移出成员")
        elif mode == "ban":
            try:
                days = max(1, min(int(self.settings.get("banDays", 30) or 30), 30))
            except (TypeError, ValueError):
                days = 30
            feats.append(f"失败后禁言 {days} 天")
        return feats

    async def _bot_group_role(self, bot, group_id: str, self_id: str = "") -> str:
        """查询机器人在群内的身份：owner / admin / member / unknown。

        仅 OneBot（aiocqhttp）可查；QQ 官方平台没有查询机器人身份的接口，
        返回 "unknown"（由运行时禁言/踢人失败兜底提示）。
        """
        if bot is None or not group_id:
            return "unknown"
        sid = str(
            self_id
            or getattr(bot, "self_id", "")
            or getattr(bot, "bot_uin", "")
            or ""
        )
        if not sid:
            return "unknown"
        try:
            info = await bot.call_action(
                action="get_group_member_info",
                group_id=int(group_id),
                user_id=int(sid),
                no_cache=True,
            )
            role = str((info or {}).get("role", "")).lower()
            if role in ("owner", "admin", "member"):
                return role
        except Exception as e:
            logger.debug("查询机器人群身份失败：%s", e)
        return "unknown"

    async def _notify_missing_permission(self, session, reason: str = "") -> None:
        """群内开启了需管理员权限的功能、但机器人执行失败时，向群内提示一次。

        按群冷却（6 小时），避免每次验证/惩罚都刷屏。
        """
        group_id = str(getattr(session, "group_id", "") or "")
        if not group_id:
            return
        feats = self._admin_required_features()
        if not feats:
            return
        now = time.time()
        if now - float(self._perm_warn_at.get(group_id, 0) or 0) < _PERM_WARN_COOLDOWN:
            return
        self._perm_warn_at[group_id] = now
        text = (
            "⚠️ 机器人缺少群管理员权限，以下功能未生效：\n"
            f"· {'、'.join(feats)}\n"
            "请把机器人设为群管理员；或在控制台关闭以上功能。"
        )
        if reason:
            text += f"\n（{reason}）"
        try:
            await self._send_text_to_session(session, text)
            logger.info("[chiral] 已提示群 %s 补充机器人权限", group_id)
        except Exception as e:
            logger.debug("[chiral] 权限提示发送失败：group=%s err=%s", group_id, e)

    async def _apply_penalty(self, session) -> bool:
        """验证失败/超时惩罚：按 penaltyMode 执行禁言或移出群。

        - QQ 官方平台：ban → restrict_chat_setting 禁言（默认 30 天，最大 30 天）；
          kick → batch_remove_members 移出群（需管理端开启权限）
        - OneBot/aiocqhttp：kick → set_group_kick；ban → set_group_ban
        无需惩罚（none）时返回 True。
        """
        mode = self._effective_penalty_mode()
        if mode == "none":
            return True
        platform = self._normalize_platform(
            str(getattr(session, "platform", "") or "")
        )
        bot = getattr(session, "bot_ref", None)
        group_id = str(getattr(session, "group_id", "") or "")
        user_id = str(getattr(session, "user_id", "") or "")
        if not group_id or not user_id:
            return False

        if self._normalize_platform(platform).startswith("qqofficial"):
            if mode == "ban":
                days = max(1, min(int(self.settings.get("banDays", 30) or 30), 30))
                ok = await mute_group_member(bot, group_id, user_id, days)
                if ok:
                    logger.info(
                        "[chiral] 已禁言 %s 天：group=%s user=%s", days, group_id, user_id
                    )
                else:
                    await self._notify_missing_permission(session, "禁言未执行")
                return ok
            ok = await remove_group_members(bot, group_id, [user_id])
            if not ok:
                await self._notify_missing_permission(session, "移出成员未执行")
            return ok

        # OneBot v11（aiocqhttp）
        try:
            gid, uid = int(group_id), int(user_id)
        except (TypeError, ValueError):
            return False
        if bot is None:
            return False
        try:
            if mode == "ban":
                days = max(1, min(int(self.settings.get("banDays", 30) or 30), 30))
                await bot.call_action(
                    action="set_group_ban",
                    group_id=gid,
                    user_id=uid,
                    duration=days * 86400,
                )
            else:
                await bot.call_action(
                    action="set_group_kick",
                    group_id=gid,
                    user_id=uid,
                    reject_add_request=False,
                )
            return True
        except Exception as e:
            logger.warning(
                "惩罚执行失败（%s）：group=%s user=%s err=%s", mode, gid, uid, e
            )
            await self._notify_missing_permission(session, "惩罚执行失败")
            return False

    async def _mute_session_user(self, session, seconds: int) -> bool:
        """验证开始时禁言用户（muteDuringVerify 开关控制，通过后解除）。

        QQ 官方平台走 restrict_chat_setting（禁言至验证截止时刻）；
        OneBot 平台走 set_group_ban（时长=验证剩余秒数）。

        返回 False 表示已尝试但失败（通常是机器人不是群管理员），
        调用方据此向群内提示补充权限。
        """
        if not self.settings.get("muteDuringVerify", True):
            return True
        seconds = int(seconds or 0)
        if seconds <= 0:
            return True
        platform = self._normalize_platform(
            str(getattr(session, "platform", "") or "")
        )
        bot = getattr(session, "bot_ref", None)
        group_id = str(getattr(session, "group_id", "") or "")
        user_id = str(getattr(session, "user_id", "") or "")
        if not group_id or not user_id:
            return True
        try:
            if platform.startswith("qqofficial"):
                expire = datetime.now(timezone(timedelta(hours=8))) + timedelta(
                    seconds=seconds
                )
                ok = await mute_group_member_until(bot, group_id, user_id, expire)
                if not ok:
                    logger.warning(
                        "验证期间禁言失败：group=%s user=%s", group_id, user_id
                    )
                    return False
            else:
                await bot.call_action(
                    action="set_group_ban",
                    group_id=int(group_id),
                    user_id=int(user_id),
                    duration=seconds,
                )
            logger.info(
                "[chiral] 验证期间禁言 %s 秒：group=%s user=%s", seconds, group_id, user_id
            )
            # 标记确由本插件施加的禁言；后续即使配置关闭也需解除，避免遗留禁言
            session.muted_by_verifier = True  # type: ignore[attr-defined]
            return True
        except Exception as e:
            logger.warning(
                "验证期间禁言失败：group=%s user=%s err=%s", group_id, user_id, e
            )
            return False

    async def _unmute_session_user(self, session) -> None:
        """解除验证期间禁言（验证通过/绕过/权限范围变更后调用）。"""
        if not getattr(session, "muted_by_verifier", False) and not self.settings.get(
            "muteDuringVerify", True
        ):
            return
        platform = self._normalize_platform(
            str(getattr(session, "platform", "") or "")
        )
        bot = getattr(session, "bot_ref", None)
        group_id = str(getattr(session, "group_id", "") or "")
        user_id = str(getattr(session, "user_id", "") or "")
        if not group_id or not user_id:
            return
        try:
            if platform.startswith("qqofficial"):
                ok = await unmute_group_member(bot, group_id, user_id)
            else:
                await bot.call_action(
                    action="set_group_ban",
                    group_id=int(group_id),
                    user_id=int(user_id),
                    duration=0,
                )
                ok = True
            if ok:
                session.muted_by_verifier = False  # type: ignore[attr-defined]
        except Exception as e:
            logger.debug(
                "解除禁言失败：group=%s user=%s err=%s", group_id, user_id, e
            )

    async def _recall_event_message(self, event: AstrMessageEvent) -> None:
        """撤回验证用户刚发送的错误回答。"""
        bot = getattr(event, "bot", None)
        if bot is None:
            return
        message_id = getattr(event.message_obj, "message_id", None)
        if not message_id:
            return
        try:
            await bot.call_action(action="delete_msg", message_id=int(message_id))
        except Exception as e:
            logger.debug("撤回错误回答失败：%s", e)

    # ---------- 题目/点选反馈消息撤回（验证成功后清理画面） ----------

    @staticmethod
    def _attach_send_capture(event: AstrMessageEvent, session) -> None:
        """挂接适配器底层发送方法，记录机器人本会话发出的消息 ID。

        QQ 官方适配器的出站消息最终都会经 event._post_send_one() 发送并
        返回带 id 的响应——在事件实例上包一层即可捕获所有 yield 发出的
        消息（题目、点选反馈等），存入 session.sent_message_ids，
        验证成功后统一撤回。非 QQ 官方平台无该方法时静默跳过。
        """
        if session is None:
            return
        try:
            seen = getattr(session, "_capture_event_ids", None)
            if seen is None:
                session._capture_event_ids = set()
                seen = session._capture_event_ids
            if id(event) in seen:
                return
            orig = getattr(event, "_post_send_one", None)
            if not callable(orig):
                return

            async def wrapper(chain, stream=None):
                ret = await orig(chain, stream)
                mid = (
                    ret.get("id")
                    if isinstance(ret, dict)
                    else getattr(ret, "id", None)
                )
                if mid:
                    try:
                        session.sent_message_ids.append(str(mid))
                    except Exception:
                        pass
                return ret

            event._post_send_one = wrapper  # type: ignore[method-assign]
            seen.add(id(event))
        except Exception as e:
            logger.debug("挂接消息捕获失败：%s", e)

    async def _recall_session_messages(self, session, ids) -> None:
        """撤回验证成功前的题目与点选反馈消息（保留最终判定结果）。

        QQ 官方平台仅支持撤回 2 分钟内自己发出的群消息（DELETE
        /v2/groups/{group_openid}/messages/{message_id}），超时失败静默忽略；
        OneBot 平台走 delete_msg。
        """
        if not ids:
            return
        platform = self._normalize_platform(
            str(getattr(session, "platform", "") or "")
        )
        bot = getattr(session, "bot_ref", None)
        group_id = str(getattr(session, "group_id", "") or "")
        recalled = 0
        for mid in ids:
            if not mid:
                continue
            try:
                if platform.startswith("qqofficial"):
                    ok = await recall_group_message(bot, group_id, mid)
                else:
                    await bot.call_action(action="delete_msg", message_id=int(mid))
                    ok = True
            except Exception as e:
                logger.debug("撤回消息异常（%s）：%s", mid, e)
                continue
            if ok:
                recalled += 1
        if recalled:
            logger.info(
                "[chiral] 验证成功，已撤回 %d/%d 条过程消息：group=%s user=%s",
                recalled,
                len(ids),
                group_id,
                getattr(session, "user_id", "?"),
            )

    # ================= 工具方法 =================

    @staticmethod
    def _normalize_platform(platform: str) -> str:
        """归一化平台名：小写并去掉分隔符。

        AstrBot QQ 官方适配器的平台名为 "qq_official" / "qq_official_webhook"
        （带下划线），归一化后统一为 "qqofficial..."。
        """
        return (
            str(platform or "")
            .lower()
            .replace("_", "")
            .replace("-", "")
            .replace(" ", "")
            .strip()
        )

    @classmethod
    def _platform_supports_buttons(cls, platform: str) -> bool:
        """QQ 官方机器人平台支持 inline keyboard 区域按钮。"""
        name = cls._normalize_platform(platform)
        return name.startswith("qqofficial")

    def _mention_chain(self, user_id: str, platform: str = "") -> List:
        """构造 @ 用户的消息段。

        QQ 官方平台的 @ 以 markdown 标签（<qqbot-at-user/>）发送，仅在
        markdown 消息中渲染为真实的 @；可用 sendAt 配置整体关闭。
        """
        if not self.settings.get("sendAt", True):
            return []
        return [Comp.At(qq=user_id)]

    def _build_region_action_rows(self, session) -> List:
        """构造手性碳区域点选按钮（仅 QQ 官方平台）。"""
        if not self.settings.get("sendButtons", True):
            return []
        if not self._platform_supports_buttons(
            str(getattr(session, "platform", "") or "")
        ):
            return []
        token = str(getattr(session, "button_token", "") or "")
        cols = str(self.settings.get("buttonGridCols", "ABCDE"))
        try:
            rows = max(1, int(self.settings.get("buttonGridRows", 3)))
        except (TypeError, ValueError):
            rows = 3

        chain: List = []
        codes = build_grid_codes(cols, rows)
        # 每行最多 5 个按钮（官方键盘限制）
        per_row = 5
        for i in range(0, len(codes), per_row):
            row_codes = codes[i : i + per_row]
            buttons = []
            for code in row_codes:
                buttons.append(
                    Comp.Button(
                        id=f"chiral:answer:{token}:{code}",
                        label=code,
                        action=Comp.Button.CallbackAction(
                            data={
                                "group_id": str(session.group_id),
                                "user_id": str(session.user_id),
                                "code": code,
                                "token": token,
                            }
                        ),
                        style=Comp.Button.Style.PRIMARY,
                    )
                )
            chain.append(Comp.ActionRow(buttons=buttons))
        # 控制按钮：换题 / 重置 / 提交答案，独占最后一行
        chain.append(
            Comp.ActionRow(
                buttons=[
                    Comp.Button(
                        id=f"chiral:ctrl:{token}:renew",
                        label="🎲 换题",
                        action=Comp.Button.CallbackAction(
                            data={
                                "group_id": str(session.group_id),
                                "user_id": str(session.user_id),
                                "action": "renew",
                                "token": token,
                            }
                        ),
                        style=Comp.Button.Style.DEFAULT,
                    ),
                    Comp.Button(
                        id=f"chiral:ctrl:{token}:reset",
                        label="🔄 重置",
                        action=Comp.Button.CallbackAction(
                            data={
                                "group_id": str(session.group_id),
                                "user_id": str(session.user_id),
                                "action": "reset",
                                "token": token,
                            }
                        ),
                        style=Comp.Button.Style.DEFAULT,
                    ),
                    Comp.Button(
                        id=f"chiral:ctrl:{token}:submit",
                        label="✅ 提交",
                        action=Comp.Button.CallbackAction(
                            data={
                                "group_id": str(session.group_id),
                                "user_id": str(session.user_id),
                                "action": "submit",
                                "token": token,
                            }
                        ),
                        # 与区域按钮的 PRIMARY 区分：SUCCESS 映射为
                        # QQ 官方 style=1（蓝色线框/蓝字），文字颜色不同更醒目
                        style=Comp.Button.Style.SUCCESS,
                    ),
                ]
            )
        )
        return chain

    def _format_test_result(self, result, test_answer, session=None) -> str:
        """格式化测试模式的答题结果（附正确答案、用时与尝试次数）。"""
        verdict = "✅ 答对了！" if result.passed else (
            "❌ 次数用完，测试结束（正式场景会踢人）。" if result.failed else "❌ 答错了。"
        )
        lines = [
            f"🧪 【测试模式】{verdict}",
            f"· 正确答案：{self._format_answer_value(test_answer)}",
        ]
        # 用时（秒）
        elapsed = None
        if session is not None:
            created_at = getattr(session, "created_at", None)
            if isinstance(created_at, (int, float)):
                elapsed = max(0, round(time.time() - created_at))
        if elapsed is not None:
            lines.append(f"· 用时：{elapsed} 秒")
        # 尝试次数（已用/总数，如 1/3 次）
        if session is not None:
            used = getattr(session, "attempts", None)
            total = getattr(session, "max_attempts", None)
            if isinstance(used, int) and isinstance(total, int) and total > 0:
                lines.append(f"· 尝试次数：{min(used, total)}/{total} 次")
            else:
                lines.append(f"· 剩余次数：{result.remaining_attempts} 次")
        else:
            lines.append(f"· 剩余次数：{result.remaining_attempts} 次")
        return "\n".join(lines)

    def _format_answer_value(self, answer) -> str:
        if isinstance(answer, (list, tuple)):
            return "、".join(str(a).upper() for a in answer) if answer else "（未知）"
        return str(answer)

    def _format_session_answer(self, session) -> str:
        """格式化进行中会话的正确答案。"""
        if session.verify_type == VERIFY_MATH:
            expr = self.verifier.get_math_expr(session)
            return f"{expr} = {session.answer}"
        return self._format_answer_value(session.answer)

    def _is_master(self, platform: str, user_id: str) -> bool:
        """判断是否为主人账号。

        支持两种配置格式（_conf_schema.json 中推荐字符串列表）：
        - 字符串："123456" 或 "aiocqhttp:123456"（平台:QQ，平台留空匹配所有）
        - 兼容旧对象格式：{"platform": "...", "userId": "...", "enabled": true}
        """
        accounts = self.settings.get("masterAccounts") or []
        for acc in accounts:
            if isinstance(acc, dict):
                # 兼容旧对象格式
                if not acc.get("enabled", True):
                    continue
                acc_platform = str(acc.get("platform", "")).strip()
                acc_user = str(acc.get("userId", "")).strip()
            elif isinstance(acc, str) and acc.strip():
                s = acc.strip()
                if ":" in s:
                    acc_platform, acc_user = (p.strip() for p in s.split(":", 1))
                else:
                    acc_platform, acc_user = "", s
            else:
                continue
            if acc_user == str(user_id) and (
                not acc_platform or acc_platform == platform
            ):
                return True
        return False

    async def _require_group_admin(self, event: AstrMessageEvent):
        """校验指令发起者是群管理员（owner/admin）或 AstrBot 管理员。

        Returns:
            (是否通过, 未通过时的提示消息)
        """
        if not self._resolve_group_id(event):
            return False, "请在群聊中使用该指令。"
        try:
            if event.is_admin():
                return True, ""
        except Exception:
            pass

        bot = getattr(event, "bot", None)
        group_id = self._resolve_group_id(event)
        user_id = str(event.get_sender_id() or "")
        if bot is not None and group_id and user_id:
            try:
                info = await bot.call_action(
                    action="get_group_member_info",
                    group_id=int(group_id),
                    user_id=int(user_id),
                    no_cache=True,
                )
                role = str(info.get("role", ""))
                if role in ("admin", "owner"):
                    return True, ""
            except Exception as e:
                logger.debug("查询群成员角色失败：%s", e)
        return False, "⛔ 该指令需要群管理员权限。"

    @staticmethod
    def _umo_group_id(value: str) -> str:
        """从完整 UMO 提取群会话 ID；普通群号/openid 原样返回。"""
        value = str(value or "").strip()
        match = re.match(r"^[^:]+:GroupMessage:(.+)$", value, re.IGNORECASE)
        return match.group(1).strip() if match else value

    def _group_list_entries(self) -> List[str]:
        """读取并规范化群白/黑名单，兼容旧配置中的换行/逗号字符串。"""
        raw = self.settings.get("groupList", [])
        if isinstance(raw, str):
            items = re.split(r"[\r\n,，;；]+", raw)
        elif isinstance(raw, (list, tuple, set)):
            items = list(raw)
        else:
            items = []
        return list(dict.fromkeys(str(x).strip() for x in items if str(x).strip()))

    def _listed_group_ids(self) -> List[str]:
        """供运行日志展示：从群列表中提取可识别的群 ID。"""
        ids = (self._umo_group_id(item) for item in self._group_list_entries())
        return list(dict.fromkeys(gid for gid in ids if gid))

    def _verification_enabled(self) -> bool:
        """全局是否启用验证（与群聊权限模式合并：disabled 表示停用）。"""
        mode = str(self.settings.get("groupPermissionMode", "none") or "none").strip().lower()
        return mode != "disabled"

    def _group_permission_allowed(self, group_id: str, umo: str = "") -> bool:
        """群聊权限第一道门槛：none / whitelist / blacklist / disabled。

        白/黑名单条目可为完整 UMO（精确匹配），也可只填群号/group_openid。
        """
        mode = str(self.settings.get("groupPermissionMode", "none") or "none").strip().lower()
        if mode == "disabled":
            return False
        if mode not in ("whitelist", "blacklist"):
            return True
        group_id = str(group_id or "").strip()
        umo = str(umo or "").strip()
        entries = self._group_list_entries()
        matched = False
        for entry in entries:
            if umo and entry.casefold() == umo.casefold():
                matched = True
                break
            # 完整 UMO 按平台 + 消息类型 + 群 ID 精确匹配；不同平台不能仅因 ID 相同而放行。
            if re.match(r"^[^:]+:GroupMessage:.+$", entry, re.IGNORECASE):
                continue
            # 不带 UMO 前缀的条目按群号 / group_openid 比较。
            if entry.casefold() == group_id.casefold():
                matched = True
                break
        return matched if mode == "whitelist" else not matched

    def _resolve_group_id(self, event: AstrMessageEvent) -> str:
        gid = None
        try:
            gid = event.get_group_id()
        except Exception:
            gid = None
        if not gid:
            gid = getattr(event.message_obj, "group_id", None)
        return str(gid) if gid else ""

    def _resolve_at_target(self, event: AstrMessageEvent) -> str:
        """从指令消息中解析被 @ 的用户 QQ。"""
        try:
            for seg in event.get_messages():
                if isinstance(seg, Comp.At):
                    return str(seg.qq)
        except Exception:
            pass
        return ""

    def _raw_field(self, raw, field_name: str):
        if raw is None:
            return None
        if isinstance(raw, dict):
            return raw.get(field_name)
        return getattr(raw, field_name, None)

    def _help_text(self) -> str:
        return (
            "🧪 手性碳入群验证（Chiral carbon verification）\n"
            "新成员入群需在限时内找出分子图中含手性碳的区域，"
            "答错次数用完或超时将被踢出。\n"
            "QQ 官方机器人平台可直接点击区域按钮作答；"
            "其他平台发送区域代号作答。\n\n"
            "管理指令（需群管理员）：\n"
            "· chiral enable / disable —— 开启/关闭本群验证\n"
            "· chiral mode carbon|math —— 切换验证模式\n"
            "· chiral hard true|false —— 困难模式（答出全部区域）\n"
            "· chiral hint true|false —— 是否请求 API 提示\n"
            "· chiral source local|auto|api —— 本群题源（default 跟随全局）\n"
            "· chiral api <url> —— 本群远程 API 地址（default 跟随全局）\n"
            "· chiral stats —— 本群验证统计\n"
            "· chiral config —— 本群验证配置\n"
            "· chiral bypass @用户 —— 绕过验证\n"
            "· chiral reverify @用户 —— 重新发起验证\n"
            "· chiral test [carbon|math] —— 测试验证流程（不踢人不计统计）\n"
            "· chiral test cancel / answer —— 取消测试 / 公布答案\n"
            "· 群聊权限模式 / 群列表 —— 在插件配置中设置（先筛选群，再看分群开关）\n\n"
            "附带功能：\n"
            "· chiral smiles <SMILES> —— 离线分析手性碳（需 RDKit）"
        )

    def _format_smiles_result(self, result) -> str:
        lines = []
        if result.error:
            lines.append("⚠️ " + result.error)
            lines.append("")
        lines.append("🧬 SMILES 手性分析结果")
        lines.append("· SMILES：%s" % result.smiles)
        if result.formula:
            lines.append("· 分子式：%s" % result.formula)
        if result.mol_weight:
            lines.append("· 分子量：%.3f" % result.mol_weight)
        lines.append("· 手性碳数量：%d" % result.num_chiral_centers)
        for cc in result.chiral_centers:
            config = cc.configuration if cc.configuration != "?" else "未判定"
            lines.append("  - %s：构型 %s" % (cc.atom_label, config))
        if result.is_chiral:
            lines.append("✅ 该分子存在手性碳，具有手性。")
        else:
            lines.append("❌ 未检测到手性碳，该分子（当前结构）不具有手性。")
        if result.is_meso:
            lines.append("ℹ️ 该分子可能为内消旋体（meso）。")
        return "\n".join(lines)
