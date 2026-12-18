"""验证器核心：验证会话管理、答案校验、超时处理。

与平台解耦：发送消息、踢人等平台操作通过构造时传入的回调函数完成，
便于离线单元测试。

流程：

    开始验证 → 尝试手性碳题目（API）→ 失败降级为数学题
    答对 → 通过；答错 → 减少剩余次数；次数用完 → 失败
    超时 → 失败
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import random
import re
import secrets
import tempfile
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

try:  # 插件包内使用相对导入；独立测试脚本回退为直接导入
    from .carbon_api import CarbonQuestion, fetch_carbon_question
except ImportError:  # pragma: no cover
    from carbon_api import CarbonQuestion, fetch_carbon_question

# 验证类型
VERIFY_CARBON = "carbon"
VERIFY_MATH = "math"

# 验证状态
STATUS_PENDING = "pending"
STATUS_PASSED = "passed"
STATUS_FAILED = "failed"
STATUS_EXPIRED = "expired"
STATUS_BYPASSED = "bypassed"

# 答案格式：区域代号（字母数字），多个之间用空格或逗号等分隔
# 解析规则：空格优先作为分隔符（如 "A B C"），段内再兼容
# 中英文逗号、顿号、分号（如 "A,B，C、D"），混用同样支持
_REGION_COMMA_RE = re.compile(r"[,，、;；]+")


def parse_region_codes(raw_answer: str) -> List[str]:
    """解析用户输入的区域代号列表（不区分大小写）。

    空格优先作为分隔符，其次兼容中英文逗号（, ，）、
    顿号（、）与分号（; ；），各类分隔符可混合使用。
    """
    codes: List[str] = []
    for chunk in str(raw_answer).strip().split():
        for part in _REGION_COMMA_RE.split(chunk):
            part = part.strip().upper()
            if part:
                codes.append(part)
    return codes


def build_grid_codes(cols: str, rows: int) -> List[str]:
    """生成区域按钮网格代号（按行排列）。

    Args:
        cols: 列代号字符串，如 "ABCDE"（第 1 个字符对应第 1 列）
        rows: 行数（从 1 开始）

    Returns:
        代号列表，如 ["A1","B1","C1","D1","E1","A2",...,"E3"]
    """
    out: List[str] = []
    clean_cols = [c for c in str(cols).strip().upper() if c.isalnum()]
    for r in range(1, max(1, int(rows)) + 1):
        for c in clean_cols:
            out.append(f"{c}{r}")
    return out


@dataclass
class VerifySession:
    """一个正在进行的验证会话。"""

    group_id: str
    user_id: str
    umo: str  # unified_msg_origin，用于主动发消息
    verify_type: str  # VERIFY_CARBON / VERIFY_MATH
    answer: object  # 手性碳模式为 List[str] 区域代号；数字模式为 int
    max_attempts: int
    expires_at: float
    hard_mode: bool = False
    attempts: int = 0
    created_at: float = field(default_factory=time.time)
    image_path: Optional[str] = None  # 手性碳题目图片的本地路径
    region_count: int = 0
    platform: str = ""
    is_test: bool = False  # 测试模式会话：不写统计、超时/失败不踢人
    button_selections: List[str] = field(default_factory=list)  # 按钮已选区域
    button_token: str = field(default_factory=lambda: secrets.token_hex(16))  # 当前题目按钮令牌
    renew_count: int = 0  # 已换题次数
    sent_message_ids: List[str] = field(default_factory=list)  # 已发出的题目/反馈消息 ID（成功后撤回用）
    _capture_event_ids: set = field(default_factory=set)  # 已挂接捕获的事件（内部）

    @property
    def remaining_attempts(self) -> int:
        return max(0, self.max_attempts - self.attempts)

    def is_expired(self) -> bool:
        return time.time() >= self.expires_at


@dataclass
class CheckResult:
    """答案校验结果。"""

    correct: bool
    passed: bool = False  # 验证整体通过
    failed: bool = False  # 验证整体失败（次数用完）
    remaining_attempts: int = 0
    message: str = ""


class Verifier:
    """验证器：管理所有活跃会话并执行验证流程。"""

    def __init__(
        self,
        storage,
        settings,
        send_to_session: Callable[[VerifySession, str], Awaitable[None]],
        kick_user: Callable[[VerifySession], Awaitable[bool]],
        recall_message: Optional[Callable[[VerifySession], Awaitable[None]]] = None,
    ):
        """
        Args:
            storage: Storage 实例（持久化群配置与验证记录）
            settings: 全局设置（dict）
            send_to_session: 异步回调，向验证会话所在群发送纯文本消息
            kick_user: 异步回调，将验证会话的用户踢出群，返回是否成功
            recall_message: 异步回调，撤回验证用户的最新一条消息（可选）
        """
        self._storage = storage
        self._settings = settings
        self._send = send_to_session
        self._kick = kick_user
        self._recall = recall_message
        self._sessions: Dict[Tuple[str, str], VerifySession] = {}
        self._tasks: Dict[Tuple[str, str], List[asyncio.Task]] = {}

    # ---------- 会话键 ----------

    @staticmethod
    def session_key(group_id: str, user_id: str) -> Tuple[str, str]:
        return (str(group_id), str(user_id))

    @staticmethod
    def question_image_path(group_id: str, user_id: str) -> str:
        """生成题目图片路径：按群 + 用户隔离，避免跨群同号覆盖。"""
        digest = hashlib.sha1(
            f"{group_id}:{user_id}".encode("utf-8", errors="replace")
        ).hexdigest()[:12]
        return os.path.join(tempfile.gettempdir(), f"chiral_q_{os.getpid()}_{digest}.png")

    def _verify_timeout_seconds(self) -> int:
        """读取并保护验证超时配置，避免 0/负数导致会话立即过期。"""
        value = self._settings.get("verifyTimeout", 120)
        if value is None:
            return 120
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return 120

    # ---------- 查询 ----------

    def get_session(self, group_id: str, user_id: str) -> Optional[VerifySession]:
        return self._sessions.get(self.session_key(group_id, user_id))

    def cancel_session(self, group_id: str, user_id: str) -> bool:
        """管理端取消验证会话（不写记录、不踢人）。存在则取消并返回 True。"""
        key = self.session_key(group_id, user_id)
        if key not in self._sessions:
            return False
        self._cancel_session(key)
        return True

    def is_verifying(self, group_id: str, user_id: str) -> bool:
        return self.session_key(group_id, user_id) in self._sessions

    def active_session_count(self) -> int:
        return len(self._sessions)

    def snapshot_sessions(self) -> List[dict]:
        """导出所有进行中会话的快照（供 WebUI 监控面板展示）。"""
        now = time.time()
        out: List[dict] = []
        for (gid, uid), s in self._sessions.items():
            out.append(
                {
                    "group_id": gid,
                    "user_id": uid,
                    "umo": s.umo,
                    "verify_type": s.verify_type,
                    "attempts": s.attempts,
                    "remaining_attempts": s.remaining_attempts,
                    "max_attempts": s.max_attempts,
                    "hard_mode": s.hard_mode,
                    "region_count": s.region_count,
                    "platform": s.platform,
                    "created_at": s.created_at,
                    "expires_at": s.expires_at,
                    "expires_in": max(0, round(s.expires_at - now)),
                    "is_test": s.is_test,
                }
            )
        out.sort(key=lambda x: x["created_at"])
        return out

    # ---------- 开始验证 ----------

    async def _fetch_carbon_question(self, cfg: dict) -> Optional[CarbonQuestion]:
        """按题源配置获取一道手性碳题目。

        题源解析优先级：分群配置 > 全局配置，默认本地生成：
        - local（默认）：仅本地随机生成（需 rdkit+pillow）
        - auto：有 API 地址时优先远程，失败自动改用本地
        - api：仅远程 API（API 地址为空时自动退回本地）

        返回 None 表示题源都不可用（调用方降级为数字验证）。
        """
        source = str(
            cfg.get("questionSource") or self._settings.get("questionSource", "local") or "local"
        ).lower()
        if source not in ("api", "local", "auto"):
            source = "local"
        api_url = str(
            cfg.get("carbonApiUrl") or self._settings.get("carbonApiUrl", "") or ""
        ).strip()
        # 未配置 API 地址时不走远程：api/auto 一律退回本地
        if not api_url:
            source = "local"

        question: Optional[CarbonQuestion] = None
        if source in ("api", "auto"):
            api_timeout = int(self._settings.get("apiTimeout", 10000))
            question = await fetch_carbon_question(
                api_url, timeout_ms=api_timeout, show_hint=cfg.get("showHint", True)
            )
        if question is None and source in ("local", "auto"):
            try:  # 延迟导入：RDKit/PIL 加载较重，仅在真正用到本地题源时加载
                from .localgen import generate_local_question
            except ImportError:  # pragma: no cover
                from localgen import generate_local_question

            try:
                local_rows = max(1, int(self._settings.get("buttonGridRows", 3)))
            except (TypeError, ValueError):
                local_rows = 3
            question = generate_local_question(
                cols=str(self._settings.get("buttonGridCols", "ABCDE")),
                rows=local_rows,
                chiral_count=str(self._settings.get("localChiralCount", "") or ""),
            )
        return question

    async def renew_question(self, group_id: str, user_id: str) -> Optional[CheckResult]:
        """换一道题：消耗一次尝试次数，并重置验证倒计时。

        返回值：
        - None：无法换题（无会话 / 题源失败，会话保留、次数不消耗）
        - CheckResult(failed=True)：尝试次数用尽，验证失败（会话已移除、
          记录已更新，惩罚由调用方执行）
        - CheckResult(failed=False)：换题成功（倒计时已重置，已选项已清空）
        """
        key = self.session_key(group_id, user_id)
        session = self._sessions.get(key)
        if session is None or session.verify_type != VERIFY_CARBON:
            return None

        # 换题计入尝试次数
        session.attempts += 1
        remaining = session.remaining_attempts
        if remaining <= 0:
            self._remove_session(key)
            self._update_record_status(session, STATUS_FAILED)
            return CheckResult(
                correct=False,
                failed=True,
                remaining_attempts=0,
                message=self._settings.get("verifyFailText", "验证失败，你错太多次啦！"),
            )

        question = await self._fetch_carbon_question(
            {**self._storage.get_group_config(group_id), "showHint": True}
        )
        if question is None:
            # 题源失败不消耗次数（退还本次换题消耗）
            session.attempts -= 1
            return None
        img_path = getattr(session, "image_path", None)
        if not img_path or not os.path.exists(img_path):
            img_path = self.question_image_path(group_id, user_id)
        try:
            with open(img_path, "wb") as f:
                f.write(base64.b64decode(question.base64))
        except Exception:
            session.attempts -= 1
            return None
        session.answer = question.regions
        session.region_count = len(question.regions)
        session.image_path = img_path
        # 换题即换令牌：旧题目消息上的按钮随之失效，避免重复点击旧题。
        session.button_token = secrets.token_hex(16)
        try:
            session.button_selections = []  # 换题后清空已选项
        except AttributeError:  # pragma: no cover
            pass

        # 重置验证倒计时（并重新调度超时/提醒定时器）
        timeout_s = self._verify_timeout_seconds()
        session.expires_at = time.time() + timeout_s
        self._reschedule_timers(session, key)

        return CheckResult(
            correct=False,
            remaining_attempts=remaining,
            message="",
        )

    def _reschedule_timers(self, session: VerifySession, key: Tuple[str, str]) -> None:
        """取消旧的超时/提醒定时器并按新的 expires_at 重新调度。"""
        old_tasks = self._tasks.pop(key, [])
        for t in old_tasks:
            try:
                t.cancel()
            except Exception:
                pass
        self._schedule_timers(session, key)

    async def start_verify(
        self,
        group_id: str,
        user_id: str,
        umo: str,
        platform: str = "",
        group_config: Optional[dict] = None,
        bot_ref=None,
        test_mode: bool = False,
    ) -> VerifySession:
        """开始一次验证。手性碳 API 失败时自动降级为数字验证。

        Args:
            test_mode: 测试模式（管理员测试指令发起）——不写验证统计，
                超时/失败不踢人。

        返回创建（或替换）的会话。发送题目消息由调用方负责
        （通过 session 中的信息组装消息链）。
        """
        key = self.session_key(group_id, user_id)
        # 已有会话先清理
        self._cancel_session(key)

        cfg = group_config or {"hardMode": False, "showHint": True}
        now = time.time()
        timeout_s = self._verify_timeout_seconds()
        max_attempts = int(self._settings.get("maxAttempts", 3))

        session: VerifySession
        question: Optional[CarbonQuestion] = None

        # 尝试手性碳题目（题源：api=仅远程 API；local=仅本地生成；auto=API 优先，失败用本地）
        if cfg.get("useCarbonMode", True):
            question = await self._fetch_carbon_question(cfg)

        if question is not None:
            img_path = self.question_image_path(group_id, user_id)
            try:
                with open(img_path, "wb") as f:
                    f.write(base64.b64decode(question.base64))
            except Exception:
                img_path = None

            session = VerifySession(
                group_id=str(group_id),
                user_id=str(user_id),
                umo=umo,
                verify_type=VERIFY_CARBON,
                answer=question.regions,
                max_attempts=max_attempts,
                expires_at=now + timeout_s,
                hard_mode=bool(cfg.get("hardMode", False)),
                image_path=img_path,
                region_count=len(question.regions),
                platform=platform,
            )
        else:
            # 降级为数字验证
            a = random.randint(1, 99)
            b = random.randint(1, 99)
            op = random.choice(["+", "-"])
            if op == "+":
                expr_answer = a + b
            else:
                expr_answer = a - b
            session = VerifySession(
                group_id=str(group_id),
                user_id=str(user_id),
                umo=umo,
                verify_type=VERIFY_MATH,
                answer=expr_answer,
                max_attempts=max_attempts,
                expires_at=now + timeout_s,
                platform=platform,
            )
            session.region_count = 0
            session.image_path = None
            session.hard_mode = False
            session._math_expr = f"{a} {op} {b}"  # type: ignore[attr-defined]

        # 保存平台 bot 引用，供超时/失败踢人使用（仅 aiocqhttp 有值）
        session.bot_ref = bot_ref  # type: ignore[attr-defined]
        session.is_test = test_mode

        self._sessions[key] = session

        # 写入验证记录（测试模式不写，避免污染统计）
        if not test_mode:
            self._storage.add_record(
                {
                    "group_id": str(group_id),
                    "user_id": str(user_id),
                    "platform": platform,
                    "type": session.verify_type,
                    "attempts": 0,
                    "status": STATUS_PENDING,
                    "created_at": now,
                }
            )

        # 启动超时与提醒任务
        self._schedule_timers(session, key)
        return session

    def get_math_expr(self, session: VerifySession) -> str:
        return getattr(session, "_math_expr", "")

    # ---------- 定时任务 ----------

    def _schedule_timers(self, session: VerifySession, key: Tuple[str, str]) -> None:
        tasks: List[asyncio.Task] = []

        timeout_s = max(1.0, session.expires_at - time.time())
        tasks.append(asyncio.create_task(self._on_timeout(session, key, timeout_s)))

        reminder_s = int(self._settings.get("reminderBeforeTimeout", 60))
        if reminder_s > 0 and reminder_s < timeout_s:
            tasks.append(
                asyncio.create_task(
                    self._on_remind(session, key, timeout_s - reminder_s, reminder_s)
                )
            )

        self._tasks[key] = tasks

    async def _on_remind(
        self, session: VerifySession, key: Tuple[str, str], delay: float, seconds_left: int
    ) -> None:
        await asyncio.sleep(delay)
        # 会话可能已被完成/移除
        if self._sessions.get(key) is not session:
            return
        try:
            template = self._settings.get(
                "timeoutReminder", "小朋友，你还有 {seconds} 秒的时间完成验证噢~"
            )
            await self._send(session, template.format(seconds=seconds_left))
        except Exception:
            pass

    async def _on_timeout(
        self, session: VerifySession, key: Tuple[str, str], delay: float
    ) -> None:
        await asyncio.sleep(delay)
        if self._sessions.get(key) is not session:
            return  # 已被完成或移除

        self._remove_session(key)
        self._update_record_status(session, STATUS_EXPIRED)

        if session.is_test:
            # 测试模式：不踢人，提示语也不同
            try:
                await self._send(session, "🧪 测试会话已超时结束（测试模式不会踢人）。")
            except Exception:
                pass
            return

        timeout_text = self._settings.get(
            "verifyTimeoutText", "验证超时啦！请重新申请入群~"
        )
        try:
            await self._send(session, timeout_text)
        except Exception:
            pass

        mode = str(self._settings.get("penaltyMode", "") or "").strip().lower()
        if mode not in ("none", "kick", "ban"):
            mode = "kick" if self._settings.get("kickOnFail", True) else "none"
        if mode != "none":
            await self._kick(session)

    # ---------- 答案校验 ----------

    def check_answer(self, group_id: str, user_id: str, raw_answer: str) -> Optional[CheckResult]:
        """校验答案。无活跃会话时返回 None。

        注意：本方法只做同步判定并更新会话/记录状态；发送消息与踢人
        由调用方根据 result.passed / result.failed 执行。
        """
        key = self.session_key(group_id, user_id)
        session = self._sessions.get(key)
        if session is None:
            return None

        session.attempts += 1
        remaining = session.remaining_attempts

        if session.verify_type == VERIFY_MATH:
            correct = _parse_int(raw_answer) == session.answer
        else:
            correct_regions = [str(r).strip().upper() for r in session.answer]
            user_regions = parse_region_codes(raw_answer)
            if session.hard_mode:
                # 困难模式：必须答出全部区域
                correct = all(r in user_regions for r in correct_regions)
            else:
                # 简单模式：答出任意一个即可
                correct = any(r in user_regions for r in correct_regions)

        if correct:
            self._remove_session(key)
            self._update_record_status(session, STATUS_PASSED)
            return CheckResult(
                correct=True,
                passed=True,
                remaining_attempts=remaining,
                message=self._settings.get("verifyPassText", "验证通过，欢迎加入本群~"),
            )

        if remaining <= 0:
            self._remove_session(key)
            self._update_record_status(session, STATUS_FAILED)
            return CheckResult(
                correct=False,
                failed=True,
                remaining_attempts=0,
                message=self._settings.get("verifyFailText", "验证失败，你错太多次啦！"),
            )

        wrong_text = self._settings.get(
            "wrongAnswerText", "回答错了呢，你还有 {remaining} 次机会，再试试看？"
        )
        return CheckResult(
            correct=False,
            remaining_attempts=remaining,
            message=wrong_text.format(remaining=remaining),
        )

    # ---------- 管理操作 ----------

    async def bypass(self, group_id: str, user_id: str) -> bool:
        """管理员绕过验证。返回是否确实移除了一个进行中的会话。"""
        key = self.session_key(group_id, user_id)
        session = self._sessions.get(key)
        existed = session is not None
        if existed:
            self._remove_session(key)
            self._update_record_status(session, STATUS_BYPASSED)
        else:
            # 没有会话时也记录一条 bypass 记录（便于统计）
            self._storage.add_record(
                {
                    "group_id": str(group_id),
                    "user_id": str(user_id),
                    "type": "-",
                    "attempts": 0,
                    "status": STATUS_BYPASSED,
                    "created_at": time.time(),
                }
            )
        return existed

    def cleanup_expired(self) -> None:
        """清理所有已过期的会话（防止定时任务丢失导致泄漏）。"""
        now = time.time()
        for key, s in list(self._sessions.items()):
            if s.is_expired():
                self._remove_session(key)
                self._update_record_status(s, STATUS_EXPIRED)

    async def shutdown(self) -> None:
        """插件卸载：取消所有定时任务。"""
        for key in list(self._tasks.keys()):
            for t in self._tasks.get(key, []):
                t.cancel()
        self._tasks.clear()
        self._sessions.clear()

    # ---------- 内部工具 ----------

    def _remove_session(self, key: Tuple[str, str]) -> None:
        self._sessions.pop(key, None)
        for t in self._tasks.pop(key, []):
            t.cancel()

    def _cancel_session(self, key: Tuple[str, str]) -> None:
        self._remove_session(key)

    def _update_record_status(self, session: VerifySession, status: str) -> None:
        if getattr(session, "is_test", False):
            return  # 测试模式不写统计
        try:
            # 追加一条最终状态记录（pending 记录保留用于统计时间线）
            self._storage.add_record(
                {
                    "group_id": session.group_id,
                    "user_id": session.user_id,
                    "platform": session.platform,
                    "type": session.verify_type,
                    "attempts": session.attempts,
                    "status": status,
                    "completed_at": time.time(),
                }
            )
        except Exception:
            pass


def _parse_int(text: str) -> Optional[int]:
    try:
        return int(text.strip())
    except (ValueError, TypeError, AttributeError):
        return None
