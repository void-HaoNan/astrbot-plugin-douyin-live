"""当前消息和连发合并必须保留发送者与 @ 对象。"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import message_chain


def main() -> int:
    failures = []

    def check(name: str, actual: str, expected: str) -> None:
        if actual != expected:
            failures.append(f"{name}: 期望 {expected!r}，实际 {actual!r}")

    check(
        "多人@",
        message_chain.render_one(message_chain.make("danmaku", "小明", "@小红 @小刚 你俩看")),
        "[弹幕] 小明（艾特 小红、小刚）：@小红 @小刚 你俩看",
    )
    check(
        "全角和重复@",
        message_chain.render_one(message_chain.make("danmaku", "小明", "＠大肥鱼 @大肥鱼 在吗")),
        "[弹幕] 小明（艾特 大肥鱼）：＠大肥鱼 @大肥鱼 在吗",
    )
    check(
        "空观众昵称",
        message_chain.render_one(message_chain.make("danmaku", "", "你好")),
        "[弹幕] 观众：你好",
    )
    check(
        "空主播昵称",
        message_chain.render_one(message_chain.make("mic", "", "你好")),
        "[麦克风] 主播：你好",
    )

    batch = message_chain.make("danmaku", "观众", "（刚才几条弹幕）甲：@乙 你看")
    batch["at"] = []
    if "艾特" in message_chain.render_one(batch):
        failures.append("批量消息把内层 @ 错归到外层发送者")

    merged = message_chain.merge_burst([
        message_chain.make("danmaku", "小明", "@小红 看", ts=1),
        message_chain.make("danmaku", "小明", "@小刚 也看", ts=1.2),
    ])
    check(
        "连发@合并",
        message_chain.render(merged),
        "[弹幕] 小明（艾特 小红、小刚）：@小红 看@小刚 也看",
    )

    if failures:
        for failure in failures:
            print(" -", failure)
        return 1
    print("发送者与 @ 标注测试通过：多人/全角/去重/空昵称/批量/连发")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
