"""手性碳验证 API 客户端。

与参考项目 crystelf-plugin（手性碳入群验证玩法原创者）使用相同的接口契约：

    POST {carbonApiUrl}/captcha/chiralCarbon/getChiralCarbonCaptcha
    body: {"answer": true, "hint": <bool>}
    响应: {"status": ..., "data": {"data": {"regions": ["A", ...], "base64": "..."}}}

base64 可能带 "data:image/png;base64," 前缀，会自动剥离。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

import aiohttp


@dataclass
class CarbonQuestion:
    """一道手性碳验证题。"""

    base64: str  # 纯 base64 图片数据（已剥离 data: 前缀）
    regions: List[str]  # 含手性碳的区域代号列表


def _parse_response(payload: dict) -> Optional[CarbonQuestion]:
    """从 API 响应中解析题目；格式异常返回 None。"""
    if not isinstance(payload, dict):
        return None

    carbon_data = None
    data = payload.get("data")
    if isinstance(data, dict):
        inner = data.get("data")
        if isinstance(inner, dict):
            carbon_data = inner
        else:
            carbon_data = data

    if not isinstance(carbon_data, dict):
        return None

    base64_str = carbon_data.get("base64")
    regions = carbon_data.get("regions")

    if not base64_str or not isinstance(regions, list) or not regions:
        return None

    base64_str = str(base64_str)
    if base64_str.startswith("data:"):
        # 形如 data:image/png;base64,xxxx
        base64_str = base64_str.split(",", 1)[1] if "," in base64_str else ""

    if not base64_str:
        return None

    normalized: List[str] = []
    for item in regions:
        if item is None:
            continue
        code = str(item).strip().upper()
        if code:
            normalized.append(code)
    if not normalized:
        return None

    return CarbonQuestion(base64=base64_str, regions=normalized)


async def fetch_carbon_question(
    api_url: str, timeout_ms: int = 10000, show_hint: bool = True
) -> Optional[CarbonQuestion]:
    """请求一道手性碳验证题。

    失败时返回 None（由调用方决定降级为数字验证）。
    """
    url = api_url.rstrip("/") + "/captcha/chiralCarbon/getChiralCarbonCaptcha"
    timeout = aiohttp.ClientTimeout(total=max(1, timeout_ms // 1000))
    body = {"answer": True, "hint": bool(show_hint)}

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=body) as resp:
                if resp.status != 200:
                    return None
                payload = await resp.json(content_type=None)
    except Exception:
        return None

    return _parse_response(payload)
