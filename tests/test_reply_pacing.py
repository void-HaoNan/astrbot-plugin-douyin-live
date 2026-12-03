"""被动回复节奏：只用 reply_performance 的最终 mic 限额，不再叠加 speech_pace。

弹幕和麦克风各用各的上限；高人流弹幕的 cap 也不能把设置里的低上限抬到 8。
"""
from __future__ import annotations

import ast
import asyncio
import os
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
MAIN = os.path.join(PLUGIN, "main.py")
if PLUGIN not in sys.path:
    sys.path.insert(0, PLUGIN)

from mic_burst import defer_reason, is_question, merge_mic_segments

METHODS = ("_mic_limits", "_mic_burst_flush", "_mic_deferred_flush", "_reply_to_mic")


def load_adapter_class():
    tree = ast.parse(open(MAIN, encoding="utf-8").read())
    owner = next(node for node in tree.body
                 if isinstance(node, ast.ClassDef) and node.name == "DouyinLiveAdapter")
    wanted = [node for node in owner.body
              if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in METHODS]
    missing = set(METHODS) - {node.name for node in wanted}
    if missing:
        raise AssertionError(f"生产方法缺失：{sorted(missing)}")
    namespace = {
        "time": time,
        "asyncio": asyncio,
        "logger": types.SimpleNamespace(info=lambda *a, **k: None,
                                        warning=lambda *a, **k: None,
                                        debug=lambda *a, **k: None),
        "decide_flush": lambda *args, **kwargs: "quiet",
        "merge_mic_segments": merge_mic_segments,
        "is_question": is_question,
        "defer_reason": defer_reason,
        "prompt_contract": types.SimpleNamespace(mic_decide=lambda all_: "",
                                                 mic_merged_note=lambda: ""),
        "_mic_param": lambda key, default, cast=float: cast({
            "mic.reply_per_minute": 6,
            "mic.reply_cooldown": 8.0,
            "mic.reply_cap": 2,
            "mic.burst_silence": 2.5,
            "mic.max_span": 12.0,
        }.get(key, default)),
        "_mic_pace": lambda: 3.0,
    }
    module = ast.fix_missing_locations(ast.Module(
        body=[ast.ClassDef(name="PacingAdapter", bases=[], keywords=[],
                           body=wanted, decorator_list=[])], type_ignores=[]))
    exec(compile(module, "main.py", "exec"), namespace)
    return namespace["PacingAdapter"]


def make_adapter(PacingAdapter):
    adapter = object.__new__(PacingAdapter)
    adapter._mic_reply_times = []
    adapter._last_mic_reply = 0.0
    adapter._speech_queue = types.SimpleNamespace(qsize=lambda: 0)
    adapter.defer_calls = []
    adapter.reply_calls = []
    adapter.buffer_calls = []
    adapter._mic_defer = lambda *args: adapter.defer_calls.append(args)

    async def reply(nickname, merged, count=1):
        adapter.reply_calls.append((nickname, merged, count))

    adapter._reply_to_mic = reply
    return adapter


def run_burst(adapter, segments, replies, gap):
    now = time.time()
    adapter._mic_burst = {"segments": list(segments), "first": now, "last": now,
                          "nickname": "主播"}
    adapter._mic_reply_times = [now] * replies
    adapter._last_mic_reply = now - gap
    asyncio.run(adapter._mic_burst_flush())
    return adapter


def check_burst(PacingAdapter, failures, reply_performance, speech_pace,
                effective, speech_factor):
    original_effective = reply_performance.effective
    original_factor = speech_pace.factor
    reply_performance.effective = lambda: effective
    speech_pace.factor = lambda: speech_factor
    try:
        # 6 条/分、间隔 5 秒：按最终限额 9 条/分、2.5 秒应该放行；
        # 旧写法把 6/3 和 8*3 变成 2 条/分、24 秒，会错误地攒着。
        adapter = run_burst(make_adapter(PacingAdapter), ["第一段", "第二段"], 6, 5.0)
        if adapter.defer_calls or len(adapter.reply_calls) != 1:
            failures.append(f"mic 最终限额没有生效：defer={adapter.defer_calls} "
                            f"reply={adapter.reply_calls}")
        adapter = run_burst(make_adapter(PacingAdapter), ["第一段"], 0, 1.0)
        if not adapter.defer_calls or adapter.defer_calls[0][3] != "cooldown":
            failures.append(f"mic 冷却应按最终 2.5 秒判定：defer={adapter.defer_calls}")
    finally:
        reply_performance.effective = original_effective
        speech_pace.factor = original_factor


def check_reply_gate(PacingAdapter, failures, reply_performance, speech_pace):
    original_effective = reply_performance.effective
    original_factor = speech_pace.factor
    reply_performance.effective = lambda: {"mic_per_minute": 9, "mic_cooldown": 100.0}
    speech_pace.factor = lambda: 3.0
    adapter = make_adapter(PacingAdapter)
    adapter._mic_reply_all = lambda: True
    adapter._turn_claim = lambda *args: True
    adapter._turn_begin = lambda *args: None
    adapter._scene_prefetch = lambda: None
    adapter._speech_backlog = lambda: False
    adapter._buffer_pending = lambda *args: adapter.buffer_calls.append(args)
    adapter._current_platform = lambda: "douyin"
    adapter._voice_direct_enabled = lambda: False
    adapter.commit_chat = lambda *args, **kwargs: None
    now = time.time()
    adapter._mic_reply_times = []
    adapter._last_mic_reply = now - 10.0
    try:
        asyncio.run(PacingAdapter._reply_to_mic(adapter, "主播", "随便聊聊", 1))
        if not adapter.buffer_calls:
            failures.append("_reply_to_mic 没按最终 100 秒冷却先攒着，仍用了原始 3 秒")
    finally:
        reply_performance.effective = original_effective
        speech_pace.factor = original_factor


def check_danmaku_cap(failures):
    from lib import reply_performance, settings

    import danmaku

    original_get = settings.get
    original_effective = reply_performance.effective
    reply_performance.effective = lambda: {"mic_per_minute": 9, "mic_cooldown": 2.5}
    adapter = object.__new__(danmaku.DanmakuMixin)
    try:
        for cap, rate, expected in ((5, 30, 5), (12, 30, 8), (3, 10, 3), (2, 1, 2)):
            settings.get = lambda key, default=None, _cap=cap: (
                _cap if key == "danmaku.reply_per_minute" else original_get(key, default))
            policy = adapter._traffic_policy(rate)
            if policy["budget"] != expected:
                failures.append(f"弹幕上限 {cap}、人流 {rate}: budget={policy['budget']} 期望 {expected}")
    finally:
        settings.get = original_get
        reply_performance.effective = original_effective


def main() -> int:
    failures = []
    try:
        PacingAdapter = load_adapter_class()
    except AssertionError as error:
        print(f"FAIL {error}")
        return 1
    sys.modules.pop("lib", None)
    from lib import reply_performance, speech_pace

    with tempfile.TemporaryDirectory():
        check_burst(PacingAdapter, failures, reply_performance, speech_pace,
                    {"mic_per_minute": 9, "mic_cooldown": 2.5}, 3.0)
        check_reply_gate(PacingAdapter, failures, reply_performance, speech_pace)
        check_danmaku_cap(failures)

    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("被动回复节奏测试通过：mic 只用最终限额、弹幕独立且高人流不抬高低 cap")
    return 0


if __name__ == "__main__":
    sys.exit(main())
