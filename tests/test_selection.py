"""弹幕筛选：分数、动态门槛、动态预算、快照礼物加权、积压更挑。"""
from __future__ import annotations

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_welcome_facts import DanmakuMixin


def main() -> int:
    failures = []
    adapter = object.__new__(DanmakuMixin)
    adapter._reply_times = []
    adapter._speech_queue = type("Q", (), {"qsize": lambda self: 0})()
    adapter._traffic_policy = lambda rate: (
        {"mode": "low", "threshold": 0, "budget": 6} if rate <= 6 else
        {"mode": "mid", "threshold": min(30, int(6 + (rate - 6) * 1.5)), "budget": 12} if rate <= 25 else
        {"mode": "high", "threshold": 40, "budget": 8})

    import danmaku
    danmaku.random.randint = lambda a, b: 0

    def score(text, affinity=None):
        return adapter._score_danmaku("同名", text, affinity=affinity)

    with tempfile.TemporaryDirectory() as tmp:
        legacy = os.path.join(tmp, "gift_accum.json")
        with open(legacy, "w", encoding="utf-8") as handle:
            handle.write('{"同名": 100}')

        plain = score("哈哈哈")
        emoji = score("[看][看]")
        gift = score("哈哈哈", {"viewer_key": "douyin:fake-a", "gift_battery": 100})
        other_same_name = score("哈哈哈", {"viewer_key": "douyin:fake-b", "gift_battery": 0})
        if emoji >= plain:
            failures.append(f"纯表情应该比普通聊天低，emoji={emoji} plain={plain}")
        if gift <= plain:
            failures.append(f"快照礼物应该加权，gift={gift} plain={plain}")
        if other_same_name != plain:
            failures.append("同名 UID 不应读取昵称旧档或他人的礼物权重")

        adapter._present_until = 0.0
        if adapter._accept_danmaku("路人", "[看][看]", 1):
            failures.append("离场时普通表情不该回")

        adapter._present_until = time.time() + adapter.PRESENT_SECONDS
        for rate in (1, 3, 5):
            adapter._reply_times = []
            if not adapter._accept_danmaku("路人", "[看][看]", rate):
                failures.append(f"在场且安静（{rate} 条/分）应该全回")

        adapter._reply_times = []
        if not adapter._accept_danmaku("路人", "哈哈哈", 10):
            failures.append("10 条/分时普通聊天应该回")
        adapter._reply_times = []
        if adapter._accept_danmaku("路人", "[看][看]", 10):
            failures.append("10 条/分时纯表情不该回")

        adapter._reply_times = []
        if not adapter._accept_danmaku("路人", "大肥鱼 这个怎么弄？", 25):
            failures.append("25 条/分时点名提问应该回")
        adapter._reply_times = []
        if adapter._accept_danmaku("路人", "哈哈哈", 25):
            failures.append("25 条/分时普通聊天不该回")

        adapter._reply_times = [time.time()] * 12
        if adapter._accept_danmaku("路人", "大肥鱼 这个怎么弄？", 25):
            failures.append("超过动态预算还在回")

        adapter._reply_times = []
        adapter._speech_queue = type("Q", (), {"qsize": lambda self: 3})()
        if adapter._accept_danmaku("路人", "哈哈哈", 10):
            failures.append("语音积压时不该再收普通聊天")

    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("弹幕筛选测试通过：快照礼物加权、同名不串档、门槛/预算/积压")
    return 0


if __name__ == "__main__":
    sys.exit(main())
