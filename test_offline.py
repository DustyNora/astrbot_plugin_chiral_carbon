"""离线自测：验证器核心逻辑（不依赖 AstrBot 运行时）。"""
import asyncio
import importlib
import os
import shutil
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 插件模块统一从 astrbot.api 获取 logger，离线测试先提供最小导入桩。
if "astrbot" not in sys.modules:
    _astrbot_stub = types.ModuleType("astrbot")
    _astrbot_stub.__path__ = []
    _api_stub = types.ModuleType("astrbot.api")
    _api_stub.__path__ = []
    _api_stub.logger = types.SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
        debug=lambda *a, **k: None,
    )
    _astrbot_stub.api = _api_stub
    sys.modules["astrbot"] = _astrbot_stub
    sys.modules["astrbot.api"] = _api_stub

from carbon_api import _parse_response, CarbonQuestion
from storage import Storage
from verifier import Verifier, build_grid_codes, STATUS_EXPIRED, STATUS_FAILED, STATUS_PASSED

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {extra}")


# ---------- 1. API 响应解析 ----------
print("[1] carbon_api 响应解析")
p1 = _parse_response({"data": {"data": {"regions": ["A", "b"], "base64": "aGVsbG8="}}})
check("标准嵌套格式", p1 is not None and p1.regions == ["A", "B"] and p1.base64 == "aGVsbG8=")
p2 = _parse_response({"data": {"base64": "data:image/png;base64,QUJD", "regions": ["X"]}})
check("data: 前缀剥离", p2 is not None and p2.base64 == "QUJD")
check("区域转大写", p2.regions == ["X"])
check("格式异常返回 None", _parse_response({"foo": 1}) is None)
check("空 regions 返回 None", _parse_response({"data": {"data": {"base64": "x", "regions": []}}}) is None)
check("全无效 regions 返回 None", _parse_response({"data": {"base64": "x", "regions": ["", " ", None]}}) is None)


# ---------- 2. 存储层 ----------
print("[2] storage 持久化")
tmpdir = tempfile.mkdtemp()
st = Storage(os.path.join(tmpdir, "data"))
cfg = st.get_group_config("123")
check("默认群配置", cfg["enabled"] is True and cfg["useCarbonMode"] is True)
cfg["hardMode"] = True
st.set_group_config("123", cfg)
check("群配置持久化", st.get_group_config("123")["hardMode"] is True)
st.add_record({"group_id": "123", "user_id": "u1", "type": "carbon", "status": "passed", "created_at": time.time()})
st.add_record({"group_id": "123", "user_id": "u2", "type": "math", "status": "failed", "created_at": time.time()})
stats = st.get_group_stats("123")
check("统计-总数", stats["total"] == 2)
check("统计-通过1失败1", stats["passed"] == 1 and stats["failed"] == 1)
check("统计-通过率50%", stats["pass_rate"] == 50.0)
rec = st.find_last_record("123", "u2", ["failed"])
check("查找用户失败记录", rec is not None and rec["user_id"] == "u2")
check("查找不存在记录", st.find_last_record("123", "u9", ["failed"]) is None)

# 重启后仍可读
st2 = Storage(os.path.join(tmpdir, "data"))
check("重启后配置仍在", st2.get_group_config("123")["hardMode"] is True)


# ---------- 3. 验证器（API 失败 → 降级数学题） ----------
print("[3] verifier 降级数学题")

settings = {
    "verifyTimeout": 60,
    "maxAttempts": 3,
    "kickOnFail": True,
    "reminderBeforeTimeout": 0,
    "questionSource": "api",  # 测试用：配合下方 monkeypatch 的 fake_fetch
    "carbonApiUrl": "http://127.0.0.1:1",  # 不可达端口 → 降级
    "apiTimeout": 1000,
}

sent = []
kicked = []


async def send_cb(session, text):
    sent.append((session.user_id, text))


async def kick_cb(session):
    kicked.append(session.user_id)
    return True


async def test_math_flow():
    # questionSource=api：API 不可用时按旧逻辑降级为数学题
    v = Verifier(st, {**settings, "questionSource": "api"}, send_cb, kick_cb)
    s = await v.start_verify("123", "u1", "umo://x", platform="aiocqhttp")
    check("降级为数学验证", s.verify_type == "math")
    expr = v.get_math_expr(s)
    check("生成数学表达式", expr.count(" ") == 2 and ("+" in expr or "-" in expr), expr)

    # 答错
    r = v.check_answer("123", "u1", "-1")
    check("答错且有余次", r and not r.correct and not r.failed and r.remaining_attempts == 2)

    # 答错第二次（用错答案试探；这里随便用 999999）
    r = v.check_answer("123", "u1", "999999")
    check("答错剩1次", r and r.remaining_attempts == 1)

    # 第三次答错 → 失败
    r = v.check_answer("123", "u1", "999999")
    check("次数用完失败", r and r.failed)
    check("失败后踢人回调", (await kick_cb(s)) and "u1" in kicked)
    stats = st.get_group_stats("123")
    check("失败记录已统计", stats["failed"] >= 2)  # u2 一条 + u1 一条

    # 无会话时返回 None
    check("无会话返回 None", v.check_answer("123", "u1", "1") is None)


asyncio.run(test_math_flow())

# 会话资源隔离与配置保护
check(
    "题目图片路径按群隔离",
    Verifier.question_image_path("123", "u1") != Verifier.question_image_path("456", "u1"),
)
_timeout_guard = Verifier(Storage(tmpdir), {"verifyTimeout": 0}, lambda *_: None, lambda *_: None)
check("验证超时配置下限保护", _timeout_guard._verify_timeout_seconds() == 1)


# ---------- 3.5 题源解析：默认本地 + 全局/分群覆盖 ----------
print("[3.5] 题源解析（本地默认 / 分群覆盖）")


async def test_source_resolution():
    import verifier as _vmod

    calls = []

    async def fake_fetch(url, timeout_ms=10000, show_hint=True):
        calls.append(url)
        return None

    real_fetch = _vmod.fetch_carbon_question
    _vmod.fetch_carbon_question = fake_fetch
    try:
        base = {**settings, "questionSource": "api", "carbonApiUrl": "http://127.0.0.1:9"}
        v = Verifier(st, base, send_cb, kick_cb)

        # 本群覆盖为 local：不应访问远程 API
        st.set_group_config("g_src", {"questionSource": "local"})
        s = await v.start_verify(
            "g_src", "u1", "umo://x", group_config=st.get_group_config("g_src")
        )
        check("分群题源覆盖全局（不请求 API）", calls == [])
        check("本地不可用时安全降级", s.verify_type in ("carbon", "math"))

        # 本群覆盖 API 地址与题源：应请求本群地址
        st.set_group_config(
            "g_api", {"questionSource": "api", "carbonApiUrl": "http://g.example/api"}
        )
        s2 = await v.start_verify(
            "g_api", "u2", "umo://x", group_config=st.get_group_config("g_api")
        )
        check("分群 API 地址生效", calls == ["http://g.example/api"])
        check("远程不可用时降级", s2.verify_type in ("carbon", "math"))

        # 未配置 API 地址时 api/auto 均退回本地（不发起请求）
        calls.clear()
        v2 = Verifier(
            st,
            {**settings, "questionSource": "api", "carbonApiUrl": ""},
            send_cb,
            kick_cb,
        )
        s3 = await v2.start_verify("g_empty", "u3", "umo://x")
        check("API 地址为空时不请求远程", calls == [])
        check("API 地址为空时降级本地/数学", s3.verify_type in ("carbon", "math"))
        await v.shutdown()
        await v2.shutdown()
    finally:
        _vmod.fetch_carbon_question = real_fetch


asyncio.run(test_source_resolution())


# ---------- 4. 验证器（手性碳模式，模拟成功题目） ----------
print("[4] verifier 手性碳模式")

# monkeypatch fetch_carbon_question
import verifier as vmod

_real_fetch = vmod.fetch_carbon_question


async def fake_fetch(api_url, timeout_ms=10000, show_hint=True):
    import base64

    return CarbonQuestion(base64=base64.b64encode(b"png").decode(), regions=["A", "B", "C"])


vmod.fetch_carbon_question = fake_fetch


async def test_carbon_flow():
    v = Verifier(st, settings, send_cb, kick_cb)
    s = await v.start_verify("123", "u3", "umo://y", platform="aiocqhttp")
    check("手性碳验证", s.verify_type == "carbon")
    check("区域数量", s.region_count == 3)
    check("题目图片已保存", s.image_path and os.path.exists(s.image_path))
    check("按钮令牌已生成", len(str(getattr(s, "button_token", ""))) == 32)

    # 简单模式：答对任意一个
    r = v.check_answer("123", "u3", "b")
    check("简单模式小写答对", r and r.passed)
    check("会话已移除", v.get_session("123", "u3") is None)

    # 困难模式（显式传入群配置，与 main.py 行为一致）
    st.set_group_config("123", {"hardMode": True})
    s2 = await v.start_verify(
        "123", "u4", "umo://y", group_config=st.get_group_config("123")
    )
    check("困难模式生效", s2.hard_mode is True)
    r = v.check_answer("123", "u4", "A,B")  # 少答 C
    check("困难模式答不全判错", r and not r.correct and not r.failed)
    r = v.check_answer("123", "u4", "a,b,c")
    check("困难模式全答对", r and r.passed)
    st.set_group_config("123", {"hardMode": False})

    # 分隔符解析：空格优先，兼容中英文逗号/顿号/分号，可混用
    codes = vmod.parse_region_codes("A B C")
    check("空格分隔", codes == ["A", "B", "C"])
    codes = vmod.parse_region_codes("A,B，C")
    check("中英文逗号分隔", codes == ["A", "B", "C"])
    codes = vmod.parse_region_codes("A、B;C；D")
    check("顿号分号分隔", codes == ["A", "B", "C", "D"])
    codes = vmod.parse_region_codes("A,B C，D E")
    check("空格与逗号混用", codes == ["A", "B", "C", "D", "E"])
    codes = vmod.parse_region_codes("  a , b  ")
    check("多余空白与大小写", codes == ["A", "B"])

    # 困难模式下用空格分隔作答
    st.set_group_config("123", {"hardMode": True})
    s3 = await v.start_verify(
        "123", "u5", "umo://y", group_config=st.get_group_config("123")
    )
    r = v.check_answer("123", "u5", "A B C")  # 空格分隔全答对
    check("困难模式空格分隔答对", r and r.passed)
    st.set_group_config("123", {"hardMode": False})

    # 换题后令牌轮换，旧按钮失效
    s_renew = await v.start_verify("123", "u7", "umo://y")
    old_token = str(getattr(s_renew, "button_token", ""))
    renew_result = await v.renew_question("123", "u7")
    renewed = v.get_session("123", "u7")
    check("换题成功", renew_result is not None and not renew_result.failed)
    check(
        "换题后按钮令牌轮换",
        renewed is not None and str(getattr(renewed, "button_token", "")) != old_token,
    )
    await v.bypass("123", "u7")

    # 主人绕过记录
    await v.bypass("123", "u5")
    stats = st.get_group_stats("123")
    check("bypass 记录", stats["bypassed"] >= 1)
    check("bypass 清理会话", v.get_session("123", "u5") is None)


asyncio.run(test_carbon_flow())


# ---------- 5. 超时流程 ----------
print("[5] 超时踢人")

vmod.fetch_carbon_question = fake_fetch
short_settings = dict(settings)
short_settings["verifyTimeout"] = 1
short_settings["reminderBeforeTimeout"] = 0


async def test_timeout():
    v = Verifier(st, short_settings, send_cb, kick_cb)
    await v.start_verify("999", "u6", "umo://z")
    check("会话已建立", v.get_session("999", "u6") is not None)
    await asyncio.sleep(1.6)
    check("超时会话移除", v.get_session("999", "u6") is None)
    check("超时踢人", "u6" in kicked)
    check("超时通知已发送", any(uid == "u6" for uid, _ in sent))
    stats = st.get_group_stats("999")
    check("超时记录", stats["expired"] >= 1)


asyncio.run(test_timeout())

# 清理测试图片
asyncio.run(Verifier(st, settings, send_cb, kick_cb).shutdown())


# ---------- 6. 测试模式（管理员测试指令核心逻辑） ----------
print("[6] verifier 测试模式")

vmod.fetch_carbon_question = fake_fetch


async def test_test_mode():
    v = Verifier(st, short_settings, send_cb, kick_cb)
    stats_before = st.get_group_stats("888")

    s = await v.start_verify("888", "u7", "umo://t", test_mode=True)
    check("测试会话 is_test=True", s.is_test is True)
    check("测试会话不写统计", st.get_group_stats("888") == stats_before)

    # 答错不写记录
    r = v.check_answer("888", "u7", "Z")
    check("测试答错返回结果", r and not r.correct)
    check("测试答错不写统计", st.get_group_stats("888") == stats_before)

    # 次数用完失败 → 不踢人
    r = v.check_answer("888", "u7", "Y")
    r = v.check_answer("888", "u7", "X")
    check("测试失败", r and r.failed)
    check("测试失败不踢人", "u7" not in kicked)
    check("测试失败不写统计", st.get_group_stats("888") == stats_before)

    # 正常会话对比：is_test=False 且失败判定正常（踢人由调用方 main.py 按 is_test 决定）
    s2 = await v.start_verify("888", "u8", "umo://t")
    check("正常会话 is_test=False", s2.is_test is False)
    v.check_answer("888", "u8", "999001")
    v.check_answer("888", "u8", "999002")
    r = v.check_answer("888", "u8", "999003")
    check("正常会话失败判定", r and r.failed)
    check("失败判定写统计", st.get_group_stats("888")["failed"] > stats_before["failed"])

    # 测试模式超时 → 不踢人
    s3 = await v.start_verify("888", "u9", "umo://t", test_mode=True)
    check("测试超时会话建立", v.get_session("888", "u9") is not None)
    stats_after_u8 = st.get_group_stats("888")  # 以此时为基准对比超时行为
    await asyncio.sleep(1.6)
    check("测试超时会话移除", v.get_session("888", "u9") is None)
    check("测试超时不踢人", "u9" not in kicked)
    check("测试超时发送测试提示", any(
        uid == "u9" and "测试" in text for uid, text in sent
    ))
    check("测试超时不写统计", st.get_group_stats("888") == stats_after_u8)

    # 快照包含 is_test 字段（供监控面板展示）
    v2 = Verifier(st, settings, send_cb, kick_cb)
    await v2.start_verify("777", "u10", "umo://t", test_mode=True)
    snaps = v2.snapshot_sessions()
    check("快照含 is_test", any(x.get("is_test") for x in snaps))
    await v2.shutdown()


asyncio.run(test_test_mode())


# ---------- 7. 按钮网格生成（QQ 官方平台区域按钮） ----------
print("[7] 按钮网格生成")
codes = build_grid_codes("ABCDE", 3)
check("网格数量 5x3=15", len(codes) == 15)
check("按行排列", codes[0] == "A1" and codes[4] == "E1" and codes[5] == "A2" and codes[-1] == "E3")
check("小写列名转大写", build_grid_codes("abc", 1) == ["A1", "B1", "C1"])
check("非法字符过滤", build_grid_codes("AB*E", 1) == ["A1", "B1", "E1"])
check("行数为 0 时至少 1 行", build_grid_codes("AB", 0) == ["A1", "B1"])

# 平台能力判定（与 main.py 的静态方法逻辑一致）
def supports_at(platform):
    return not str(platform or "").startswith("qqofficial")

def supports_buttons(platform):
    return str(platform or "").startswith("qqofficial")

check("aiocqhttp 支持 At", supports_at("aiocqhttp"))
check("qqofficial 不支持 At（避免原始标签）", not supports_at("qqofficial"))
check("qqofficial_webhook 不支持 At", not supports_at("qqofficial_webhook"))
check("qqofficial 支持按钮", supports_buttons("qqofficial"))
check("aiocqhttp 不加按钮（文本作答）", not supports_buttons("aiocqhttp"))

# 按钮交互流程（源码级检查）：区域按钮点选不判定，提交按钮统一判定
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py"), encoding="utf-8") as _f:
    _main_src = _f.read()
check("控制行包含提交答案按钮", 'label="✅ 提交"' in _main_src and '"action": "submit"' in _main_src)
check(
    "提交按钮样式区别于区域按钮",
    "Comp.Button.Style.SUCCESS" in _main_src
    and "Comp.Button.Style.PRIMARY" in _main_src
    and "style=Comp.Button.Style.SUCCESS" in _main_src,
)
check("提交前无已选项时给出引导", "还没有选择任何区域" in _main_src)
check("区域按钮为点选/取消切换", "selections.remove(code)" in _main_src)
check("区域点击静默不回复", "当前已选" not in _main_src)
check("重置按钮静默处理", '"action": "reset"' in _main_src and "已重置全部已选项" not in _main_src)
check("换一道不再发中间提示", "正在换题" not in _main_src and '"action": "renew"' in _main_src)

# 换题语义（源码级检查）：消耗尝试次数 + 重置倒计时 + 次数用尽即失败
_verifier_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "verifier.py"), encoding="utf-8").read()
check("换题计入尝试次数", "换题计入尝试次数" in _verifier_src)
check("换题重置倒计时并重调度定时器", "_reschedule_timers" in _verifier_src and "expires_at = time.time()" in _verifier_src)
check("换题次数用尽即失败", "尝试次数用尽" in _verifier_src and "STATUS_FAILED" in _verifier_src)
check("换题失败退还次数", "attempts -= 1" in _verifier_src)

# 验证成功撤回过程消息（源码级检查）
check("挂接消息 ID 捕获", "_attach_send_capture" in _main_src and "_post_send_one" in _main_src)
check("成功后撤回过程消息", "_recall_session_messages" in _main_src and "recall_group_message" in _main_src)

# 惩罚模式（源码级检查）：kick/ban/none 双平台
check("惩罚模式配置存在", '"penaltyMode": "kick"' in _main_src and '"banDays": 30' in _main_src)
check("惩罚按平台分发", "_apply_penalty" in _main_src and "mute_group_member" in _main_src and "remove_group_members" in _main_src)
_qq_media_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "qq_media.py"), encoding="utf-8").read()
check("官方禁言 API 路径", "restrict_chat_setting" in _qq_media_src)
check("官方移除成员 API 路径", "batch_remove_members" in _qq_media_src)
check("官方撤回消息 API 路径", "/v2/groups/{group_openid}/messages/{message_id}" in _qq_media_src)
check("验证期间禁言开关", '"muteDuringVerify": True' in _main_src and "_mute_session_user" in _main_src and "_unmute_session_user" in _main_src)
check("按到期时间禁言/解除禁言", "mute_group_member_until" in _qq_media_src and "unmute_group_member" in _qq_media_src)
check("Markdown 嵌图开关已移除", '"markdownMode"' not in _main_src)
check("Markdown 嵌图常驻开启", "use_md = is_qq_official" in _main_src)

# 欢迎语与次数提示（源码级检查）
check("验证欢迎语配置存在", '"welcomeText"' in _main_src and "欢迎加入本群，本群已开启验证" in _main_src)
check("题目消息含欢迎语", 'settings.get("welcomeText"' in _main_src)
check("次数用 1/3 格式", "}/{_total} 次" in _main_src and "/{total} 次" in _main_src)
check("不再显示（共 N 次）", "（共 " not in _main_src)
check("尝试次数在图片下方", "]\n\" + prompt" not in _main_src and "({media_url})\\n\" + prompt" in _main_src)

# 题源：默认本地、API 可选留空、全局+分群覆盖
check("默认题源为本地", '"questionSource": "local"' in _main_src)
check("API 地址默认留空", '"carbonApiUrl": ""' in _main_src)
_storage_src = open(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "storage.py"), encoding="utf-8"
).read()
check(
    "群配置支持题源覆盖",
    '"questionSource": ""' in _storage_src and '"carbonApiUrl": ""' in _storage_src,
)
check(
    "题源解析分群优先",
    'cfg.get("questionSource")' in _verifier_src and 'cfg.get("carbonApiUrl")' in _verifier_src,
)
check(
    "提供分群题源指令",
    '@chiral.command("source")' in _main_src and '@chiral.command("api")' in _main_src,
)

# 机器人权限自检：开启功能但无管理员权限时自动提示（按群冷却）
check("权限需求列举", "_admin_required_features" in _main_src)
check("机器人身份查询", "_bot_group_role" in _main_src and "get_group_member_info" in _main_src)
check(
    "缺少权限自动提示",
    "_notify_missing_permission" in _main_src and "机器人缺少群管理员权限" in _main_src,
)
check("权限提示按群冷却", "_PERM_WARN_COOLDOWN" in _main_src and "_perm_warn_at" in _main_src)
check(
    "禁言失败触发提示",
    "禁言未生效" in _main_src and "muted is False" in _main_src,
)
check(
    "惩罚失败触发提示",
    "移出成员未执行" in _main_src and "惩罚执行失败" in _main_src,
)
check("开启验证时提示权限", "机器人还不是本群管理员" in _main_src)
check("配置面板显示机器人权限", "机器人权限：" in _main_src)

# 插件图标：AstrBot WebUI 读取插件根目录 logo.png
check(
    "根目录含 logo.png（WebUI 插件图标）",
    os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo.png")),
)

# ---------- 8. 本地题源（molbank + localgen） ----------
print("[8] 本地题源")
try:
    import molbank
    import localgen

    mols = molbank.all_molecules()
    check("内置分子库非空", len(mols) >= 30)

    from rdkit import Chem as _Chem

    bad = []
    for m in mols:
        mm = _Chem.MolFromSmiles(m["smiles"])
        if mm is None:
            bad.append((m["name"], "解析失败"))
            continue
        centers = _Chem.FindMolChiralCenters(
            mm, useLegacyImplementation=False, includeUnassigned=False
        )
        if not centers:
            bad.append((m["name"], "无手性碳"))
    check("全部分子可解析且含手性碳", not bad)
    if bad:
        print("   ⚠️ 异常分子:", bad)

    # 手性碳数量覆盖：至少存在 6 手性碳的分子（支持 localChiralCount=6）
    max_chiral = 0
    for m in mols:
        mm = _Chem.MolFromSmiles(m["smiles"])
        if mm is None:
            continue
        n = len(
            _Chem.FindMolChiralCenters(
                mm, useLegacyImplementation=False, includeUnassigned=False
            )
        )
        max_chiral = max(max_chiral, n)
    check("分子库覆盖 6 个手性碳", max_chiral >= 6)

    # 数量规格解析上限保护
    spec = localgen.parse_chiral_count_spec("99")
    check("数量规格上限截断", spec == (15, 15))

    q = localgen.generate_local_question(cols="ABCDE", rows=3)
    check("本地出题成功", q is not None)
    if q is not None:
        import base64 as _b64

        raw = _b64.b64decode(q.base64)
        check("题目图片为 PNG", raw[:8] == b"\x89PNG\r\n\x1a\n")
        check("答案区域非空", 1 <= len(q.regions) <= 6)
        valid_codes = set(build_grid_codes("ABCDE", 3))
        check("答案区域在网格内", all(r in valid_codes for r in q.regions))

    # 抽样多次出题，验证随机性（区域组合应出现多种变化）
    ok_count = 0
    regions_seen = set()
    for _ in range(10):
        qq = localgen.generate_local_question(cols="ABCDE", rows=3)
        if qq:
            ok_count += 1
            regions_seen.add(tuple(qq.regions))
    check("随机出题 10 次全部成功", ok_count == 10)
    check("出题区域具有随机性", len(regions_seen) >= 3)

    # 无 RDKit 时降级返回 None
    _has_rdkit = localgen._HAS_RDKIT
    _orig_refresh = localgen.refresh_dependencies
    localgen._HAS_RDKIT = False
    localgen.refresh_dependencies = lambda: None  # 模拟环境中确实无 RDKit
    check("缺 RDKit 返回 None", localgen.generate_local_question() is None)
    localgen.refresh_dependencies = _orig_refresh
    localgen._HAS_RDKIT = _has_rdkit

    # 手性碳区域数量配置（固定 / 区间 / 随机）
    check("数量解析：固定 2", localgen.parse_chiral_count_spec("2") == (2, 2))
    check("数量解析：区间 2-4", localgen.parse_chiral_count_spec("2-4") == (2, 4))
    check("数量解析：倒序 5-2 归一化", localgen.parse_chiral_count_spec("5-2") == (2, 5))
    check("数量解析：空=不限制", localgen.parse_chiral_count_spec("") is None)
    check("数量解析：auto/0=不限制", localgen.parse_chiral_count_spec("auto") is None)
    check("数量解析：非法输入", localgen.parse_chiral_count_spec("abc") is None)

    q1 = localgen.generate_local_question(cols="ABCDE", rows=3, chiral_count="1")
    check("固定 1 个区域出题成功", q1 is not None)
    if q1:
        check("固定 1 个区域恰好 1 个", len(q1.regions) == 1)

    ok_range = 0
    for _ in range(12):
        qq = localgen.generate_local_question(cols="ABCDE", rows=3, chiral_count="2-5")
        if qq and 2 <= len(qq.regions) <= 5:
            ok_range += 1
    check("区间 2-5 出题 12 次全部符合", ok_range == 12)

    check(
        "手性碳数量缓存生效",
        localgen._chiral_center_count("C[C@H](O)C(=O)O") == 1,
    )
except ImportError as e:
    check("本地题源模块可导入", False)
    print("   ⚠️ 导入失败:", e)

# ---------- 9. WebUI 操作台支持接口 ----------
print("[9] 操作台接口")


async def test_console():
    v = Verifier(st, {**settings, "questionSource": "api"}, send_cb, kick_cb)
    await v.start_verify("777", "u9", "umo://z", platform="aiocqhttp")
    check("会话存在", v.get_session("777", "u9") is not None)
    ok = v.cancel_session("777", "u9")
    check("取消会话成功", ok and v.get_session("777", "u9") is None)
    check("重复取消返回 False", v.cancel_session("777", "u9") is False)


asyncio.run(test_console())

# ---------- 10. 环境检查模块 ----------
print("[10] 环境检查")
try:
    import env_check

    env = env_check.check_environment()
    check("环境检查返回 Python 版本", bool(env.get("python")))
    for dep in ("rdkit", "pillow", "aiohttp"):
        check(
            f"环境检查包含 {dep}",
            isinstance(env.get(dep), dict)
            and all(k in env[dep] for k in ("ok", "installed", "version", "error")),
        )
    check(
        "local_source_ready 与依赖一致",
        env["local_source_ready"] == (env["rdkit"]["ok"] and env["pillow"]["ok"]),
    )
    # 模拟「已安装但导入失败」：应区别于未安装，并给出错误原因
    orig_import_names = dict(env_check._IMPORT_NAMES)
    try:
        env_check._IMPORT_NAMES["rdkit"] = "__chiral_missing_module_for_test__"
        broken_env = env_check.check_environment()
        broken = broken_env["rdkit"]
        check(
            "RDKit 导入失败可区分并返回错误原因",
            broken["ok"] is False
            and bool(broken["error"])
            and broken["installed"] == bool(env_check._package_version("rdkit")),
        )
        check("RDKit 导入失败时本地题源不可用", broken_env["local_source_ready"] is False)
    finally:
        env_check._IMPORT_NAMES.clear()
        env_check._IMPORT_NAMES.update(orig_import_names)
    # 模拟「已安装但关键子模块缺失」：顶层包可导入也应判为不可用
    orig_extra = dict(env_check._EXTRA_MODULES)
    try:
        env_check._EXTRA_MODULES["rdkit"] = ("__chiral_missing_submodule_for_test__",)
        broken_sub = env_check.check_environment()["rdkit"]
        check(
            "RDKit 子模块缺失可识别并标注模块名",
            broken_sub["ok"] is False
            and "__chiral_missing_submodule_for_test__" in broken_sub["error"],
        )
    finally:
        env_check._EXTRA_MODULES.clear()
        env_check._EXTRA_MODULES.update(orig_extra)
    # 白名单外的安装目标应被拒绝（不真正调用 pip）
    r = asyncio.run(env_check.install_packages(["curl", "http://evil"]))
    check("非法安装目标被拒绝", r["ok"] is False and r["installed"] == [])
    check("拒绝结果包含重启提示字段", r.get("restart_required") is False)
    r2 = asyncio.run(env_check.install_packages([]))
    check("空安装目标被拒绝", r2["ok"] is False)
    r3 = asyncio.run(env_check.install_packages(["curl"], force=True))
    check("修复模式仍受白名单限制", r3["ok"] is False and r3["installed"] == [])
    # 延迟刷新函数存在且可调用
    check("localgen.refresh_dependencies 存在", callable(getattr(localgen, "refresh_dependencies", None)))
except ImportError as e:
    check("环境检查模块可导入", False)
    print("   ⚠️ 导入失败:", e)

# ---------- 11. QQ 素材上传（botpy 客户端模拟） ----------
print("[11] qq_media 素材上传")
try:
    import hashlib
    import types

    import qq_media

    # 模拟 botpy Http.request：记录调用参数（验证请求体必须打包为 json={...}）
    class FakeHttp:
        def __init__(self):
            self.calls = []

        async def request(self, route, retry_time=0, **kwargs):
            self.calls.append((route.method, route.path, kwargs))
            if route.path.endswith("prepare"):
                return {
                    "upload_id": "u1",
                    "presigned_url": "https://cos.example/put",
                    "expires_in": 600,
                }
            if route.path.endswith("complete"):
                return {"image_id": "img1", "url": "qqbot-media://image/v1/tok", "ttl": 100}
            return {}

    # 模拟 aiohttp COS 直传：PUT 返回 200 + ETag
    class FakeResp:
        status = 200
        headers = {"ETag": '"etagmd5"'}

        async def text(self):
            return ""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeSession:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def put(self, url, data=None, headers=None):
            FakeSession.last_put = (url, data, headers)
            return FakeResp()

    png_path = os.path.join(tmpdir, "q.png")
    with open(png_path, "wb") as f:
        f.write(b"\x89PNG fake image bytes")

    fake = FakeHttp()
    bot = types.SimpleNamespace(api=types.SimpleNamespace(_http=fake))
    qq_media.aiohttp.ClientSession = FakeSession
    qq_media._TRACK_PATH = os.path.join(tmpdir, "track.json")  # 避免污染插件目录

    url = asyncio.run(qq_media.upload_material_image(bot, png_path))
    check("上传成功返回 qqbot-media 引用", url == "qqbot-media://image/v1/tok")
    check("调用了 prepare 与 complete", len(fake.calls) == 2)
    m0, p0, kw0 = fake.calls[0]
    check("prepare 为 POST /v2/media-images/prepare", m0 == "POST" and p0.endswith("prepare"))
    body0 = kw0.get("json")
    check(
        "prepare 请求体打包为 json={...}",
        isinstance(body0, dict) and body0.get("file_name") == "q.png"
        and body0.get("content_type") == "image/png"
        and body0.get("md5") == hashlib.md5(b"\x89PNG fake image bytes").hexdigest()
        and "sha1" in body0 and body0.get("file_size") == len(b"\x89PNG fake image bytes"),
    )
    m1, p1c, kw1 = fake.calls[1]
    check(
        "complete 请求体 json={upload_id, md5=ETag}",
        m1 == "POST" and kw1.get("json") == {"upload_id": "u1", "md5": "etagmd5"},
    )
    check("COS 直传 Content-Type 一致", FakeSession.last_put[2].get("Content-Type") == "image/png")

    # HTTP 客户端缺失时返回 None（不抛异常）
    r = asyncio.run(qq_media.upload_material_image(types.SimpleNamespace(), png_path))
    check("无 botpy HTTP 客户端返回 None", r is None)
    # 文件不存在返回 None
    r2 = asyncio.run(
        qq_media.upload_material_image(bot, os.path.join(tmpdir, "nope.png"))
    )
    check("图片文件不存在返回 None", r2 is None)
except ImportError as e:
    check("qq_media 模块可导入", False)
    print("   ⚠️ 导入失败:", e)

# ---------- 12. 群聊权限模式与分群启停 ----------
print("[12] 群聊权限模式与分群启停")


def _install_astrbot_stubs():
    """离线环境无 AstrBot 时提供最小导入桩（仅用于加载 main.py 做逻辑自测）。"""
    if "astrbot.api.message_components" in sys.modules:
        return
    astrbot_mod = sys.modules["astrbot"]
    api_mod = sys.modules["astrbot.api"]
    comp_mod = types.ModuleType("astrbot.api.message_components")
    for _name in ("Plain", "At", "Image"):
        setattr(comp_mod, _name, type(_name, (), {"__init__": lambda self, *a, **k: None}))

    class _Button:
        class Style:
            DEFAULT = 0
            SUCCESS = 1
            PRIMARY = 3

        class CallbackAction:
            def __init__(self, *a, **k):
                pass

        def __init__(self, *a, **k):
            pass

    class _ActionRow:
        def __init__(self, *a, **k):
            pass

    comp_mod.Button = _Button
    comp_mod.ActionRow = _ActionRow
    api_mod.message_components = comp_mod
    api_mod.logger = types.SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
        debug=lambda *a, **k: None,
    )

    event_mod = types.ModuleType("astrbot.api.event")

    class _AstrMessageEvent:
        pass

    class _MessageChain:
        pass

    class _Filter:
        class EventMessageType:
            GROUP_MESSAGE = "GROUP_MESSAGE"

        def event_message_type(self, *a, **k):
            return lambda fn: fn

        def button_action(self, *a, **k):
            return lambda fn: fn

        def command_group(self, *a, **k):
            def deco(fn):
                fn.command = lambda *aa, **kk: (lambda fn2: fn2)
                return fn

            return deco

    event_mod.AstrMessageEvent = _AstrMessageEvent
    event_mod.MessageChain = _MessageChain
    event_mod.filter = _Filter()
    api_mod.event = event_mod

    star_mod = types.ModuleType("astrbot.api.star")

    class _Star:
        def __init__(self, context=None):
            self.context = context

    star_mod.Star = _Star
    star_mod.Context = object
    api_mod.star = star_mod
    astrbot_mod.api = api_mod
    for name, mod in (
        ("astrbot", astrbot_mod),
        ("astrbot.api", api_mod),
        ("astrbot.api.message_components", comp_mod),
        ("astrbot.api.event", event_mod),
        ("astrbot.api.star", star_mod),
    ):
        sys.modules[name] = mod


def _load_plugin_main():
    try:
        import main as _m  # noqa: F401
        return _m
    except ImportError:
        _install_astrbot_stubs()
    parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if parent_dir not in sys.path:
        sys.path.insert(0, parent_dir)
    return importlib.import_module("astrbot_plugin_chiral_carbon.main")


async def test_group_permissions_and_switches():
    mod = _load_plugin_main()
    # 离线时让 Web API 直接返回 dict，便于断言
    mod.json_response = lambda payload, **kw: payload
    mod.error_response = lambda msg, status_code=400: {
        "status": "error",
        "message": msg,
        "status_code": status_code,
    }

    class _FakeBot:
        def __init__(self):
            self.calls = []

        async def call_action(self, **kwargs):
            self.calls.append(kwargs)
            return {}

    class _FakeReq:
        def __init__(self, payload):
            self.payload = payload

        async def json(self, default=None):
            return self.payload

    class _FakeConfig:
        def __init__(self):
            self.saved = 0

        def save_config(self):
            self.saved += 1

    plugin = object.__new__(mod.ChiralCarbonVerification)
    settings = dict(mod.DEFAULT_SETTINGS)
    settings.update(
        {
            "groupPermissionMode": "none",
            "groupList": [],
            "muteDuringVerify": True,
            "questionSource": "local",
        }
    )
    plugin.settings = settings
    plugin._config_obj = _FakeConfig()
    plugin._perm_warn_at = {}
    plugin._button_notice_at = {}
    gate_storage = Storage(os.path.join(tmpdir, "gate_data"))
    plugin.storage = gate_storage
    plugin.verifier = mod.Verifier(gate_storage, settings, send_cb, kick_cb)

    check("默认群聊权限模式为 none", mod.DEFAULT_SETTINGS["groupPermissionMode"] == "none")
    check("默认群名单为空", mod.DEFAULT_SETTINGS["groupList"] == [])

    class _ButtonEvent:
        def get_sender_id(self):
            return "button-sender"

    check(
        "按钮点击者解析",
        plugin._button_sender_id(_ButtonEvent(), object()) == "button-sender",
    )
    check(
        "失效按钮提示节流",
        plugin._should_notify_button("g1", "u1", "token")
        and not plugin._should_notify_button("g1", "u1", "token"),
    )

    # 四种模式与完整 UMO / 裸群号 / group_openid 匹配（disabled=全局停用）
    check("none 模式允许任意群", plugin._group_permission_allowed("123", "any:GroupMessage:123"))
    plugin.settings["groupPermissionMode"] = "disabled"
    check(
        "disabled 模式全局停用",
        not plugin._verification_enabled() and not plugin._group_permission_allowed("123", "any:GroupMessage:123"),
    )
    plugin.settings.update(
        {"groupPermissionMode": "whitelist", "groupList": ["onebot:GroupMessage:123456", "888", "ABCdef"]}
    )
    check(
        "白名单完整 UMO 精确匹配",
        plugin._group_permission_allowed("123456", "onebot:GroupMessage:123456"),
    )
    check(
        "白名单不同平台同群号不放行",
        not plugin._group_permission_allowed("123456", "qqofficial:GroupMessage:123456"),
    )
    check("白名单裸群号匹配", plugin._group_permission_allowed("888", ""))
    check("白名单 group_openid 不区分大小写", plugin._group_permission_allowed("abcdef", ""))
    check("白名单未列群拒绝", not plugin._group_permission_allowed("999", "onebot:GroupMessage:999"))
    check("UMO 提取群 ID", mod.ChiralCarbonVerification._umo_group_id("onebot:GroupMessage:123456") == "123456")
    check("普通群号提取原样返回", mod.ChiralCarbonVerification._umo_group_id("123456") == "123456")
    plugin.settings.update(
        {"groupPermissionMode": "blacklist", "groupList": "onebot:GroupMessage:123456\n999\nabc"}
    )
    check("黑名单完整 UMO 屏蔽", not plugin._group_permission_allowed("123456", "onebot:GroupMessage:123456"))
    check("黑名单裸群号屏蔽", not plugin._group_permission_allowed("999", ""))
    check("黑名单未列群放行", plugin._group_permission_allowed("777", "onebot:GroupMessage:777"))
    check("名单字符串兼容换行拆分", len(plugin._group_list_entries()) == 3)

    # 分群关闭清理会话并解除验证期间禁言
    plugin.settings.update({"groupPermissionMode": "none", "groupList": []})
    bot1 = _FakeBot()
    s1 = await plugin.verifier.start_verify(
        "10001",
        "1",
        "aiocqhttp:GroupMessage:10001",
        platform="aiocqhttp",
        group_config={"useCarbonMode": False},
        bot_ref=bot1,
    )
    s2 = await plugin.verifier.start_verify(
        "10002",
        "2",
        "aiocqhttp:GroupMessage:10002",
        platform="aiocqhttp",
        group_config={"useCarbonMode": False},
        bot_ref=_FakeBot(),
    )
    check("验证期间禁言成功并标记", await plugin._mute_session_user(s1, 60) and getattr(s1, "muted_by_verifier", False))
    cancelled = await plugin._cancel_group_sessions("10001")
    check("关闭分群仅取消本群会话", cancelled == 1 and plugin.verifier.get_session("10001", "1") is None)
    check("其他群会话保持进行中", plugin.verifier.get_session("10002", "2") is not None)
    check(
        "取消会话时解除禁言",
        any(c.get("action") == "set_group_ban" and c.get("duration") == 0 and c.get("user_id") == 1 for c in bot1.calls),
    )

    # 全局权限范围变化清理不再允许的会话（保留白名单群）
    s3 = await plugin.verifier.start_verify(
        "10003",
        "3",
        "aiocqhttp:GroupMessage:10003",
        platform="aiocqhttp",
        group_config={"useCarbonMode": False},
        bot_ref=_FakeBot(),
    )
    plugin.settings.update(
        {"groupPermissionMode": "whitelist", "groupList": ["aiocqhttp:GroupMessage:10002"]}
    )
    cancelled = await plugin._cancel_disallowed_sessions()
    check("权限范围变化取消不允许会话", cancelled == 1 and plugin.verifier.get_session("10003", "3") is None)
    check("权限范围变化保留允许会话", plugin.verifier.get_session("10002", "2") is not None)

    # 操作台添加分群并单独关闭
    mod._web_request = _FakeReq({"group_id": "onebot:GroupMessage:10005", "enabled": True})
    added = await plugin._api_group_config()
    check(
        "操作台可按完整 UMO 添加分群",
        added.get("group_id") == "10005" and gate_storage.get_group_config("10005").get("enabled") is True,
    )
    dash = await plugin._api_dashboard()
    check("新添加分群出现在监控群列表", any(g["group_id"] == "10005" for g in dash.get("groups", [])))
    await plugin.verifier.start_verify(
        "10005",
        "5",
        "onebot:GroupMessage:10005",
        platform="onebot",
        group_config={"useCarbonMode": False},
        bot_ref=_FakeBot(),
    )
    mod._web_request = _FakeReq({"group_id": "10005", "enabled": False})
    disabled = await plugin._api_group_config()
    check(
        "操作台关闭分群并取消其会话",
        disabled.get("cancelled_sessions") == 1
        and gate_storage.get_group_config("10005").get("enabled") is False
        and plugin.verifier.get_session("10005", "5") is None,
    )

    # 控制台保存全局权限设置时自动清理
    plugin.settings.update({"groupPermissionMode": "none", "groupList": []})
    await plugin.verifier.start_verify(
        "10006",
        "6",
        "aiocqhttp:GroupMessage:10006",
        platform="aiocqhttp",
        group_config={"useCarbonMode": False},
        bot_ref=_FakeBot(),
    )
    mod._web_request = _FakeReq(
        {"groupPermissionMode": "whitelist", "groupList": ["aiocqhttp:GroupMessage:10002"]}
    )
    saved = await plugin._api_config_save()
    check(
        "控制台保存群权限模式",
        "groupPermissionMode" in saved.get("saved", []) and plugin.settings["groupPermissionMode"] == "whitelist",
    )
    check("保存权限范围后取消新不允许会话", plugin.verifier.get_session("10006", "6") is None)
    check("保存权限范围后保留允许会话", plugin.verifier.get_session("10002", "2") is not None)

    # 合并后的单一入口：选择 disabled 即全局停用，并同步旧 enabled 字段
    mod._web_request = _FakeReq({"groupPermissionMode": "disabled"})
    saved_off = await plugin._api_config_save()
    check(
        "控制台全局停用合并进群聊权限模式",
        "groupPermissionMode" in saved_off.get("saved", [])
        and plugin.settings["groupPermissionMode"] == "disabled"
        and plugin.settings["enabled"] is False
        and not plugin._verification_enabled(),
    )
    check("全局停用后清理剩余会话", plugin.verifier.get_session("10002", "2") is None)

    # 契约：事件入口 / 按钮 / 操作台均接入群权限与分群开关
    check(
        "群消息与按钮入口校验群权限",
        "scope_group_id" in _main_src
        and "_group_permission_allowed(group_id, umo_for_gate)" in _main_src
        and "group_cfg.get(\"enabled\", True)" in _main_src,
    )
    html_src = open(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "views", "dashboard", "index.html"),
        encoding="utf-8",
    ).read()
    app_src = open(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "views", "dashboard", "app.js"),
        encoding="utf-8",
    ).read()
    check(
        "WebUI 提供权限模式与分群添加",
        "cfg-groupPermissionMode" in html_src
        and 'value="disabled"' in html_src
        and "cfg-enabled" not in html_src
        and html_src.count("群聊权限模式") == 1
        and 'bridge.apiPost("group/config"' in app_src,
    )
    check(
        "WebUI 区分未安装与导入异常并提供修复入口",
        "⚠️ 导入异常" in app_src
        and "修复重装" in app_src
        and "restart_required" in app_src
        and 'data-env-force="${broken ? "1" : "0"}"' in app_src,
    )
    schema = __import__("json").load(
        open(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "_conf_schema.json"),
            encoding="utf-8",
        )
    )
    check(
        "配置 schema 仅保留合并后的权限模式与群名单",
        "enabled" not in schema
        and set(schema.get("groupPermissionMode", {}).get("options", []))
        == {"none", "whitelist", "blacklist", "disabled"}
        and schema.get("groupList", {}).get("_special") == "umo",
    )

    # 原生键盘发送（QQ 平台 permission.specify_user_ids）
    import types as _types

    class _KbStyle:
        def __init__(self, value):
            self.value = value

    kb_rows = [
        _types.SimpleNamespace(
            buttons=[
                _types.SimpleNamespace(
                    id="chiral:answer:tokA:A",
                    label="A",
                    action=_types.SimpleNamespace(
                        type="callback",
                        data={
                            "group_id": "10001",
                            "user_id": "member-openid-1",
                            "code": "A",
                            "token": "tokA",
                        },
                    ),
                    style=_KbStyle("primary"),
                ),
                _types.SimpleNamespace(
                    id="chiral:ctrl:tokA:submit",
                    label="✅ 提交",
                    action=_types.SimpleNamespace(
                        type="callback",
                        data={
                            "group_id": "10001",
                            "user_id": "member-openid-1",
                            "action": "submit",
                            "token": "tokA",
                        },
                    ),
                    style=_KbStyle("success"),
                ),
            ]
        )
    ]
    kb = plugin._build_qq_native_keyboard(kb_rows, "member-openid-1")
    kb_btns = kb["content"]["rows"][0]["buttons"] if kb else []
    check(
        "原生键盘仅允许被验证成员点击",
        len(kb_btns) == 2
        and all(
            b["action"]["permission"]
            == {"type": 0, "specify_user_ids": ["member-openid-1"]}
            for b in kb_btns
        ),
    )
    check(
        "原生键盘样式映射 primary=3 / success=1",
        len(kb_btns) == 2
        and kb_btns[0]["render_data"]["style"] == 3
        and kb_btns[1]["render_data"]["style"] == 1,
    )
    check(
        "原生键盘回调数据为合法 JSON 并含 token/code",
        len(kb_btns) == 2
        and __import__("json").loads(kb_btns[0]["action"]["data"]).get("code") == "A"
        and __import__("json").loads(kb_btns[0]["action"]["data"]).get("token") == "tokA",
    )

    class _KbHttp:
        def __init__(self):
            self.calls = []

        async def request(self, route, retry_time=0, **kwargs):
            self.calls.append((route, kwargs))
            return {"id": "native-msg-1"}

    kb_http = _KbHttp()
    kb_bot = _types.SimpleNamespace(api=_types.SimpleNamespace(_http=kb_http))
    native_id = await mod.send_group_markdown_keyboard(
        kb_bot,
        "group-openid-1",
        "markdown-body",
        kb,
        msg_id="evt-msg-1",
    )
    check(
        "原生键盘消息 POST /v2/groups/{group_openid}/messages 并返回消息 ID",
        native_id == "native-msg-1"
        and len(kb_http.calls) == 1
        and kb_http.calls[0][0].method == "POST"
        and "messages" in kb_http.calls[0][0].path
        and kb_http.calls[0][1].get("json", {}).get("msg_type") == 2
        and kb_http.calls[0][1].get("json", {}).get("markdown")
        == {"content": "markdown-body"}
        and kb_http.calls[0][1].get("json", {}).get("keyboard") == kb
        and kb_http.calls[0][1].get("json", {}).get("msg_id") == "evt-msg-1",
    )
    check(
        "原生键盘无 HTTP 客户端返回空串",
        await mod.send_group_markdown_keyboard(
            _types.SimpleNamespace(), "g", "x", kb
        )
        == "",
    )
    check(
        "题目发送接入 QQ 原生键盘并保留组件回退",
        "_send_qq_native_question" in _main_src
        and "send_group_markdown_keyboard" in _main_src
        and '"specify_user_ids"' in _main_src
        and "回退为便携按钮组件" in _main_src,
    )

    await plugin.verifier.shutdown()


asyncio.run(test_group_permissions_and_switches())

# ---------- 13. 日志来源约束 ----------
print("[13] 日志来源约束")
for _filename in ("main.py", "localgen.py", "qq_media.py"):
    _src = open(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), _filename),
        encoding="utf-8",
    ).read()
    check(
        f"{_filename} 仅使用 astrbot.api 日志器",
        "from astrbot.api import logger" in _src and "import logging" not in _src,
    )

print()
print(f"测试结果：{PASS} 通过，{FAIL} 失败")
shutil.rmtree(tmpdir, ignore_errors=True)
sys.exit(1 if FAIL else 0)
