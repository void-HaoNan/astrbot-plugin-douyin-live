"""麦克风回复策略测试（1.1.100 配套）：限流不再丢消息，改成攒着合并回。

跑法：
    python -X utf8 tests/test_mic_reply_flow.py
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from mic_burst import (
    decide_flush,
    defer_reason,
    is_question,
    merge_deferred,
    merge_mic_segments,
)


def check_question() -> list[str]:
    failures = []
    for text in ("你在干嘛呢", "这个怎么设置？", "能不能唱首歌", "是不是这样?"):
        if not is_question(text):
            failures.append(f"应识别为问句：{text}")
    for text in ("好的", "今天天气不错", "我继续播了"):
        if is_question(text):
            failures.append(f"不该当问句：{text}")
    return failures


def check_defer() -> list[str]:
    failures = []
    # 能回：队列没满、额度够、冷却也过了
    if defer_reason(queue_len=0, cap=3, replies_60s=2, per_minute=6, gap=10, cooldown=3) != "":
        failures.append("各项都满足时应返回空串（可以回）")
    if defer_reason(queue_len=3, cap=3, replies_60s=0, per_minute=6, gap=10, cooldown=3) != "queue":
        failures.append("队列满了应返回 queue")
    if defer_reason(queue_len=0, cap=3, replies_60s=6, per_minute=6, gap=10, cooldown=3) != "per_minute":
        failures.append("一分钟额度用完应返回 per_minute")
    if defer_reason(queue_len=0, cap=3, replies_60s=0, per_minute=6, gap=1, cooldown=3) != "cooldown":
        failures.append("冷却没到应返回 cooldown")
    if defer_reason(queue_len=1, cap=0, replies_60s=0, per_minute=0, gap=0, cooldown=0) != "queue":
        failures.append("cap 传 0 也要按 1 算，不能穿透")
    return failures


def check_merge() -> list[str]:
    failures = []
    merged = merge_deferred(["这句先攒着", "这句也攒着"])
    if "这句也攒着" not in merged:
        failures.append(f"攒着的几段应合并保留：{merged}")
    only_one = merge_deferred(["完全一样", "完全一样"])
    if only_one.count("完全一样") != 1:
        failures.append(f"完全重复的段应只留一份：{only_one}")
    if len(merge_mic_segments(["a"] * 300)) > 200:
        failures.append("合并后要截到 200 字，别撑破提示词")
    return failures


def check_flush_rule() -> list[str]:
    failures = []
    if decide_flush(now=100, first=90, last=99, silence_gap=2.5, max_span=12) != "wait":
        failures.append("刚说完不到 2.5 秒应继续等")
    if decide_flush(now=110, first=90, last=95, silence_gap=2.5, max_span=12) != "quiet":
        failures.append("安静够久应判定说完")
    if decide_flush(now=110, first=95, last=109, silence_gap=2.5, max_span=12) != "span":
        failures.append("攒超过 max_span 应强制说完")
    return failures


def main() -> int:
    failures = []
    failures += check_question()
    failures += check_defer()
    failures += check_merge()
    failures += check_flush_rule()
    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("麦克风回复策略测试通过：问句识别、额度不足先攒着、攒的段落能合并、攒话判定不变")
    return 0


if __name__ == "__main__":
    sys.exit(main())
