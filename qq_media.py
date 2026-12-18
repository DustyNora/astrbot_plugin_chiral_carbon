"""QQ 官方机器人素材管理：上传图片获取 qqbot-media:// 引用。

用于在 Markdown 消息中嵌图（单条消息实现 文字 + @ + 图片 + 按钮）。
API 流程（官方文档：素材管理）：
  1. POST /v2/media-images/prepare   申请上传 → upload_id + presigned_url
  2. PUT  <presigned_url>            直传图片二进制（Content-Type 需一致）
  3. POST /v2/media-images/complete  提交 upload_id + ETag(md5) → url
  4. 在 Markdown 中引用：![说明 #宽px #高px](qqbot-media://image/v1/<token>)

图片滑动过期：被消息引用后 90 天有效；发送时平台自动转存，发送成功后
本地的引用即可删除以释放配额（单机器人上限 100 张）。
"""

import asyncio
import hashlib
import json
import os
import random
import time
from datetime import datetime, timedelta, timezone

import aiohttp

from astrbot.api import logger

try:
    from botpy.http import Route
except ImportError:  # pragma: no cover — 离线测试环境无 botpy，提供最小替身

    class Route:  # type: ignore[no-redef]
        def __init__(self, method: str, path: str, **params):
            self.method = method
            self.path = path
            self.params = params
            self.url = f"https://api.bot.qq.com{path.format(**params)}" if params else f"https://api.bot.qq.com{path}"

# 记录已上传素材的文件（image_id 列表，用于超量清理）
_TRACK_PATH = os.path.join(
    "data", "plugin_data", "astrbot_plugin_chiral_carbon", "media_uploaded.json"
)


def _load_track() -> list:
    try:
        with open(_TRACK_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_track(items: list) -> None:
    try:
        os.makedirs(os.path.dirname(_TRACK_PATH), exist_ok=True)
        tmp_path = _TRACK_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
        os.replace(tmp_path, _TRACK_PATH)
    except Exception as e:
        logger.debug("[chiral] 素材记录写入失败：%s", e)


async def _delete_material(client, image_id: str) -> None:
    try:
        await client.request(
            Route("DELETE", "/v2/media-images/{image_id}/delete", image_id=image_id)
        )
    except Exception as e:
        logger.debug("[chiral] 素材删除失败（%s）：%s", image_id, e)


async def upload_material_image(bot, image_path: str, keep: int = 20):
    """上传本地图片到 QQ 素材管理，返回 qqbot-media:// 引用 URL。

    失败时返回 None（调用方降级为普通图片消息）。上传成功后会清理
    最旧的素材（保留最近 keep 个）。
    """
    http_client = _resolve_http_client(bot)
    if http_client is None:
        logger.warning(
            "[chiral] 素材上传跳过：未找到 botpy HTTP 客户端（bot=%r）",
            type(bot).__name__,
        )
        return None

    try:
        with open(image_path, "rb") as f:
            data = f.read()
    except Exception as e:
        logger.warning("[chiral] 读取题目图片失败：%s", e)
        return None

    md5 = hashlib.md5(data).hexdigest()
    sha1 = hashlib.sha1(data).hexdigest()
    file_name = os.path.basename(image_path) or "captcha.png"
    if not file_name.lower().endswith(".png"):
        file_name += ".png"

    try:
        # 1) 申请上传
        # 注意：botpy Http.request(route, **kwargs) 会把 kwargs 原样透传给
        # aiohttp session.request()——请求体必须打包成 json={...}，散装参数
        # 会导致 aiohttp 抛 TypeError（此前素材上传一直失败即此原因）。
        prep = await http_client.request(
            Route("POST", "/v2/media-images/prepare"),
            json={
                "file_name": file_name,
                "file_size": len(data),
                "content_type": "image/png",
                "md5": md5,
                "sha1": sha1,
            },
        )
        upload_id = prep.get("upload_id")
        presigned = prep.get("presigned_url")
        if not upload_id or not presigned:
            logger.warning("[chiral] 素材上传 prepare 返回异常：%s", prep)
            return None

        # 2) 预签名 URL 直传（Content-Type 必须与 prepare 声明一致）
        async with aiohttp.ClientSession() as session:
            async with session.put(
                presigned, data=data, headers={"Content-Type": "image/png"}
            ) as resp:
                if resp.status not in (200, 201):
                    body = await resp.text()
                    logger.warning(
                        "[chiral] 素材直传失败：HTTP %s %s", resp.status, body[:120]
                    )
                    return None
                etag = resp.headers.get("ETag", "").strip('"')

        if not etag:
            logger.warning("[chiral] 素材直传响应缺少 ETag")
            return None

        # 3) 完成上传（ETag 即文件 MD5）
        comp = await http_client.request(
            Route("POST", "/v2/media-images/complete"),
            json={"upload_id": upload_id, "md5": etag},
        )
        url = comp.get("url")
        image_id = comp.get("image_id", "")
        if not url:
            logger.warning("[chiral] 素材上传 complete 返回异常：%s", comp)
            return None

        # 4) 记录并清理最旧素材（保留最近 keep 个）
        items = _load_track()
        items.append({"image_id": image_id, "ts": time.time()})
        while len(items) > keep:
            old = items.pop(0)
            old_id = old.get("image_id")
            if old_id:
                await _delete_material(http_client, old_id)
        _save_track(items)

        logger.info("[chiral] 素材上传成功：%s", url)
        return url
    except Exception as e:
        logger.warning("[chiral] 素材上传失败：%s", e)
        return None


def _resolve_http_client(bot):
    """从 bot 引用（botpy client / api 绑定 / 适配器）解析 HTTP 客户端。"""
    if bot is None:
        return None
    api = getattr(bot, "api", None) or bot
    client = getattr(api, "_http", None)
    if client is None:
        get_client = getattr(bot, "get_client", None)
        if callable(get_client):
            inner = get_client()
            api = getattr(inner, "api", None) or inner
            client = getattr(api, "_http", None)
    return client


async def mute_group_member_until(bot, group_openid: str, member_openid: str, expire_at) -> bool:
    """禁言群成员至指定时间（QQ 官方平台，POST restrict_chat_setting，op=add）。"""
    client = _resolve_http_client(bot)
    if client is None:
        logger.warning("[chiral] 禁言跳过：未找到 botpy HTTP 客户端")
        return False
    try:
        await client.request(
            Route(
                "POST",
                "/v2/groups/{group_openid}/restrict_chat_setting",
                group_openid=group_openid,
            ),
            json={
                "members": [
                    {
                        "op": "add",
                        "member_openid": str(member_openid),
                        "mute_expire_at": expire_at.isoformat(timespec="seconds"),
                    }
                ]
            },
        )
        return True
    except Exception as e:
        logger.warning(
            "[chiral] 禁言失败：group=%s member=%s err=%s",
            group_openid,
            member_openid,
            e,
        )
        return False


async def unmute_group_member(bot, group_openid: str, member_openid: str) -> bool:
    """解除群成员禁言（QQ 官方平台，op=del，mute_expire_at 传空串立即解除）。"""
    client = _resolve_http_client(bot)
    if client is None:
        return False
    try:
        await client.request(
            Route(
                "POST",
                "/v2/groups/{group_openid}/restrict_chat_setting",
                group_openid=group_openid,
            ),
            json={
                "members": [
                    {
                        "op": "del",
                        "member_openid": str(member_openid),
                        "mute_expire_at": "",
                    }
                ]
            },
        )
        return True
    except Exception as e:
        logger.debug(
            "[chiral] 解除禁言失败：group=%s member=%s err=%s",
            group_openid,
            member_openid,
            e,
        )
        return False


async def mute_group_member(bot, group_openid: str, member_openid: str, days: int) -> bool:
    """禁言群成员 N 天（QQ 官方平台，最大 30 天；需要机器人群管理员身份）。"""
    days = max(1, min(int(days or 30), 30))
    expire = datetime.now(timezone(timedelta(hours=8))) + timedelta(days=days)
    ok = await mute_group_member_until(bot, group_openid, member_openid, expire)
    if ok:
        logger.info(
            "[chiral] 已禁言 %s 天：group=%s user=%s", days, group_openid, member_openid
        )
    return ok


async def remove_group_members(bot, group_openid: str, member_openids: list) -> bool:
    """批量移除群成员（QQ 官方平台，POST /v2/groups/{group_openid}/batch_remove_members）。

    单次最多 20 个；需要 Web 管理端/群主开启"移除群成员"权限。成功返回 True。
    """
    client = _resolve_http_client(bot)
    if client is None:
        logger.warning("[chiral] 移除成员跳过：未找到 botpy HTTP 客户端")
        return False
    ids = [str(x) for x in member_openids if str(x)][:20]
    if not ids:
        return False
    try:
        ret = await client.request(
            Route(
                "POST",
                "/v2/groups/{group_openid}/batch_remove_members",
                group_openid=group_openid,
            ),
            json={"member_openids": ids},
        )
        ok = (ret or {}).get("remove_members_result") == "success" if isinstance(ret, dict) else True
        if not ok:
            logger.warning("[chiral] 移除成员返回异常：%s", ret)
        return bool(ok)
    except Exception as e:
        logger.warning(
            "[chiral] 移除成员失败：group=%s members=%s err=%s",
            group_openid,
            ids,
            e,
        )
        return False


async def send_group_markdown_keyboard(
    bot,
    group_openid: str,
    content: str,
    keyboard: dict,
    *,
    msg_id: str = "",
    event_id: str = "",
) -> str:
    """发送 QQ 官方群 Markdown + 原生键盘消息，返回消息 ID（失败返回空串）。

    AstrBot 便携 Button API 会把按钮权限固定为 type=2（所有人可点），
    这里直接调用官方发送接口，以便透传 keyboard.action.permission
    （例如 type=0 + specify_user_ids 指定仅被验证成员可点击）。
    """
    client = _resolve_http_client(bot)
    if client is None:
        logger.warning("[chiral] 原生键盘消息跳过：未找到 botpy HTTP 客户端")
        return ""
    payload: dict = {
        "msg_type": 2,
        "markdown": {"content": str(content or "")},
        "keyboard": keyboard,
        "msg_seq": random.randint(1, 10000),
    }
    if msg_id:
        payload["msg_id"] = str(msg_id)
    if event_id:
        payload["event_id"] = str(event_id)
    try:
        ret = await client.request(
            Route(
                "POST",
                "/v2/groups/{group_openid}/messages",
                group_openid=group_openid,
            ),
            json=payload,
        )
    except Exception as e:
        logger.warning(
            "[chiral] 原生键盘消息发送失败：group=%s err=%s", group_openid, e
        )
        return ""
    if isinstance(ret, dict):
        return str(ret.get("id") or "")
    return str(getattr(ret, "id", "") or "")


async def recall_group_message(bot, group_openid: str, message_id: str) -> bool:
    """撤回机器人自己发出的群消息（官方平台，DELETE /v2/groups/.../messages/{message_id}）。

    官方限制仅 2 分钟内发送的消息可撤回；超时或无权限时失败（返回 False）。
    """
    client = _resolve_http_client(bot)
    if client is None:
        return False
    try:
        await client.request(
            Route(
                "DELETE",
                "/v2/groups/{group_openid}/messages/{message_id}",
                group_openid=group_openid,
                message_id=message_id,
            )
        )
        return True
    except Exception as e:
        logger.debug(
            "[chiral] 撤回消息失败：group=%s msg=%s err=%s", group_openid, message_id, e
        )
        return False
