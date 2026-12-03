r"""适配器解析离线测试：不需要连中台，也不需要开播。

跑法（用 AstrBot 自己的 Python，里面装了 astrbot）：
    & "C:\Users\21903\AppData\Roaming\uv\tools\astrbot\Scripts\python.exe" -X utf8 tests\test_parse_event.py

覆盖两件事：
1. 中台原生推送格式（{"nickname","text"} / {"type":"gift"} / {"type":"enter"}）必须能解析；
2. 旧 relay、空文本和其它畸形输入一律返回空 dict，不得误当成弹幕。
"""
from __future__ import annotations

import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_welcome_facts import DanmakuMixin


def load_module():
    return types.SimpleNamespace(DouyinLiveAdapter=DanmakuMixin)


def main() -> int:
    module = load_module()
    parse = module.DouyinLiveAdapter._parse_event
    failures = []

    def check(name, payload, expected):
        got = parse(payload)
        for key, value in expected.items():
            if got.get(key) != value:
                failures.append(f"{name}: {key}={got.get(key)!r} 期望 {value!r}（完整 {got!r}）")

    check("中台弹幕", {"nickname": "米塔", "text": "晚安煮播", "ts": 1, "room": ""},
          {"kind": "chat", "nickname": "米塔", "text": "晚安煮播"})
    check("中台礼物", {"type": "gift", "nickname": "A", "user_id": "u-gift",
                      "source": "bilibili", "event_id": "g-1", "total_value": 3,
                      "gift": "玫瑰", "price": 1, "count": 3, "ts": 1},
          {"kind": "gift", "nickname": "A", "user_id": "u-gift",
           "viewer_key": "bilibili:u-gift", "event_id": "g-1", "total_value": 3,
           "gift": "玫瑰", "price": 1, "count": 3})
    check("抖音进场保留 uid", {"type": "enter", "nickname": "B", "uid": "u-enter", "ts": 1},
          {"kind": "enter", "nickname": "B", "uid": "u-enter"})
    check("B站进场保留 uid", {"type": "enter", "nickname": "B2", "user_id": "u-bili"},
          {"kind": "enter", "nickname": "B2", "uid": "u-bili"})
    check("关注保留 uid", {"type": "follow", "nickname": "F", "uid": "u-follow"},
          {"kind": "follow", "nickname": "F", "uid": "u-follow"})
    check("价格是字符串", {"type": "gift", "nickname": "C", "gift": "花", "price": "10", "count": "2"},
          {"price": 10, "count": 2})
    for name, payload in (
        ("旧 relay 弹幕", {"Type": 1, "Data": json.dumps({"User": {"Nickname": "老观众"}, "Content": "点歌"})}),
        ("旧 relay 礼物", {"Type": 3, "Data": json.dumps({"Gift": "嘉年华"})}),
        ("旧 relay 进场", {"Type": 2, "Data": json.dumps({"User": {"Nickname": "新人"}})}),
        ("坏 Data", {"Type": 1, "Data": "不是 json"}),
        ("未知 Type", {"Type": 99, "Data": "{}"}),
        ("未知 type", {"type": "like", "nickname": "X"}),
        ("空弹幕", {"type": "chat", "nickname": "X", "text": "  "}),
        ("只有昵称", {"nickname": "X"}),
        ("非 dict", ["不是", "字典"]),
        ("None", None),
    ):
        got = parse(payload)
        if got != {}:
            failures.append(f"{name}: 应返回空 dict，实际 {got!r}")

    if failures:
        print("失败：")
        for item in failures[:20]:
            print(" -", item)
        return 1
    print("解析测试通过：10 个虚构事件用例")
    return 0


if __name__ == "__main__":
    sys.exit(main())
