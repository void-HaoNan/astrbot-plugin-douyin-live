"""现场汇总客户端：向 hub 的 /context/live 要一份「现在直播间什么样」。

为什么单独一个模块：插件里有五处要用这份数据（弹幕回复、主播接话、场景小结、
弹幕让路判断、说话对象分类），各处单独发一次请求既慢又可能出现「同一秒两份口径」。
这里统一取、统一缓存 3 秒，调用方只读字段。

老 hub 没有这个接口（404）或连不上时返回 None：调用方退回原来的 /screen、/desktop
两个接口，行为不变。所以这个模块上线不影响还没升级中台的机器。

字段：
    {"summary": "…", "mic_active": false,
     "screen": "屏幕上在做什么（不相关时为空）",
     "desktop": "电脑在放什么（不相关时为空）",
     "sources": {"screen": "model|rule|stale|off", ...}}
"""
from __future__ import annotations

import json
import time
import urllib.request

CACHE_SECONDS = 3.0        # 一条消息链路里只请求一次
TIMEOUT = 1.5
YIELD_SECONDS = 2.5        # 主播在说话时，弹幕回复往后让这么久
YIELD_MAX = 4.0            # 让路的绝对上限，别让弹幕无限等

#: 两条会话分开缓存：live 的摘要不含弹幕（会话历史里有），mic 的摘要含弹幕
_CACHE: dict[str, dict] = {}


def parse(payload) -> dict | None:
    """把 hub 的回包规整成固定字段；形状不对返回 None（调用方据此退回老接口）。"""
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None
    items = payload.get("items")
    if items is None:
        items = []
    if not isinstance(items, list):
        return None          # 形状不对就当没这个接口，别拿半份数据去拼上下文
    screen = ""
    desktop = ""
    screen_age = None
    desktop_age = None
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind == "screen":
            screen = str(item.get("text") or "").strip()
            screen_age = item.get("age")
        elif kind == "desktop":
            desktop = str(item.get("text") or "").strip()
            desktop_age = item.get("age")
    return {"summary": str(payload.get("summary") or "").strip(),
            "mic_active": bool(payload.get("mic_active")),
            "screen": screen, "desktop": desktop,
            "screen_age": screen_age, "desktop_age": desktop_age,
            "sources": payload.get("sources") or {}}


def fetch(hub_base: str, view: str = "live", timeout: float = TIMEOUT) -> dict | None:
    """请求一次；任何失败都返回 None，不抛异常（调用方在回复链路上，不能因为中台挂了就断话）。"""
    view = "mic" if view == "mic" else "live"
    try:
        with urllib.request.urlopen(f"{hub_base}/context/live?view={view}",
                                    timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", "ignore"))
    except Exception:  # noqa: BLE001 - 老 hub 是 404、没起是 URLError，都按「没有现场」处理
        return None
    return parse(payload)


def get(hub_base: str, view: str = "live", now: float | None = None) -> dict | None:
    """带 3 秒缓存的取数；失败也缓存（短时间内别反复打不通的接口）。"""
    view = "mic" if view == "mic" else "live"
    now = time.time() if now is None else float(now)
    slot = _CACHE.setdefault(view, {"at": 0.0, "data": None})
    if now - float(slot["at"] or 0) < CACHE_SECONDS:
        return slot["data"]
    try:
        data = fetch(hub_base, view)
    except Exception:  # noqa: BLE001 - 取数在回复链路上，任何异常都只能降级成「没有现场」
        data = None
    slot["data"] = data
    slot["at"] = now
    return data


def danmaku_gap(base: float, mic_active: bool) -> float:
    """弹幕回复前该等多久：主播正在说话就多让几秒（降优先级，不是不回）。"""
    base = max(0.0, float(base))
    if not mic_active:
        return base
    return min(base + YIELD_SECONDS, YIELD_MAX)


def reset() -> None:
    """清掉缓存（测试用）。"""
    _CACHE.clear()
