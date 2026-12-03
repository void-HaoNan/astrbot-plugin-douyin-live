"""现场汇总客户端的测试：解析、3 秒缓存、失败退回、弹幕让路。

跑法：
    python -X utf8 tests/test_live_context_client.py

不联网：`fetch` 换成假的，只测这个模块自己的判断。
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import live_context_client as client

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  ✓ " if ok else "  ✗ ") + name + ("" if ok else f" → {detail}"))
    if not ok:
        FAILS.append(f"{name} → {detail}")


PAYLOAD = {
    "ok": True, "mic_active": True,
    "items": [
        {"id": "chat:甲:1a2b", "kind": "danmaku", "text": "这歌好听", "priority": "low"},
        {"id": "screen", "kind": "screen", "text": "游戏里在打 boss"},
        {"id": "desktop", "kind": "desktop", "text": "周杰伦的歌"},
    ],
    "summary": "主播刚说：等我一下；弹幕：甲：这歌好听；屏幕上：游戏里在打 boss",
    "sources": {"screen": "model", "desktop": "rule"},
}


def case_parse() -> None:
    print("[1] 解析回包")
    data = client.parse(PAYLOAD)
    check("解析成功", data is not None, "None")
    if not data:
        return
    check("mic_active", data["mic_active"] is True, str(data["mic_active"]))
    check("屏幕", data["screen"] == "游戏里在打 boss", data["screen"])
    check("电脑声音", data["desktop"] == "周杰伦的歌", data["desktop"])
    check("摘要", data["summary"].startswith("主播刚说"), data["summary"])
    check("来源", data["sources"].get("screen") == "model", str(data["sources"]))

    print("[1b] 缺字段 / 形状不对都返回 None，不许抛")
    for bad in (None, [], {}, {"ok": False}, {"ok": True, "items": "不是列表"}):
        check(f"坏回包 {bad!r} → None", client.parse(bad) is None, repr(bad))
    empty = client.parse({"ok": True, "items": []})
    check("空现场也合法", empty is not None and empty["screen"] == "" and empty["desktop"] == "",
          str(empty))


def case_cache() -> None:
    print("[2] 3 秒缓存，两路会话各存一份")
    client.reset()
    calls = {"n": 0, "views": []}
    original = client.fetch

    def fake_fetch(_base, view="live", timeout=None):
        calls["n"] += 1
        calls["views"].append(view)
        return {"summary": view, "mic_active": False, "screen": "", "desktop": ""}

    client.fetch = fake_fetch
    try:
        live_first = client.get("http://127.0.0.1:8897", now=1000.0)
        live_second = client.get("http://127.0.0.1:8897", now=1001.0)
        mic_first = client.get("http://127.0.0.1:8897", "mic", now=1001.0)
        live_third = client.get("http://127.0.0.1:8897", now=1004.0)
    finally:
        client.fetch = original
    check("live 3 秒内只请求一次", calls["views"].count("live") == 2, str(calls["views"]))
    check("mic 单独请求一次", calls["views"].count("mic") == 1, str(calls["views"]))
    check("live 缓存内容一致", live_first == live_second, f"{live_first} vs {live_second}")
    check("两路摘要不串", mic_first["summary"] == "mic" and live_first["summary"] == "live",
          f"{mic_first} / {live_first}")
    check("过期后重新取", live_third is not None, str(calls))


def case_failure() -> None:
    print("[3] 中台不通：返回 None，且不反复重试")
    client.reset()
    calls = {"n": 0}
    original = client.fetch

    def broken(_base, view="live", timeout=None):
        calls["n"] += 1
        raise ConnectionError("中台挂了")

    client.fetch = broken

    def safe_get(now):
        try:
            return client.get("http://127.0.0.1:8897", now=now)
        except Exception as error:  # 测试要证明「不抛」
            FAILS.append(f"get 抛了异常：{error}")
            return "raised"

    try:
        one = safe_get(2000.0)
        two = safe_get(2001.0)
    finally:
        client.fetch = original
    check("返回 None 而不是抛", one is None and two is None, f"{one} / {two}")
    check("失败也缓存 3 秒", calls["n"] == 1, f"实际 {calls['n']} 次")


def case_gap() -> None:
    print("[4] 主播说话时弹幕让路")
    check("不在说话：保持原间隔", client.danmaku_gap(0.8, False) == 0.8,
          str(client.danmaku_gap(0.8, False)))
    check("在说话：往后让 2.5 秒", client.danmaku_gap(0.8, True) == 3.3,
          str(client.danmaku_gap(0.8, True)))
    check("让路有上限", client.danmaku_gap(3.0, True) == client.YIELD_MAX,
          str(client.danmaku_gap(3.0, True)))
    check("负数当 0", client.danmaku_gap(-5, False) == 0.0, str(client.danmaku_gap(-5, False)))


def main() -> int:
    case_parse()
    case_cache()
    case_failure()
    case_gap()
    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：")
        for item in FAILS:
            print(" -", item)
        return 1
    print("现场汇总客户端测试通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
