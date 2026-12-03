"""上下文档位必须真正改变直连提示词拼接，而不是只改界面标签。"""
from __future__ import annotations

import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.join(os.path.dirname(HERE), "main.py")


def load_module():
    spec = importlib.util.spec_from_file_location("douyin_context_profile_test", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main() -> int:
    module = load_module()
    failures = []
    adapter = object.__new__(module.DouyinLiveAdapter)
    profile = {"value": "balanced"}
    adapter._voice_setting = lambda key, default: profile["value"] if key == "voice.context_profile" else default
    adapter._voice_context_lines = lambda: 8
    adapter._recent_lines = lambda _n: "主播：上一句"
    adapter._live_ctx = lambda _view: {"dialog_summary": "刚才的小结", "summary": "【弹幕】观众：你好\n【屏幕】游戏"}
    shared_calls = []
    def shared_context(_n):
        shared_calls.append(_n)
        return "[QQ] 其它平台的话"
    adapter._shared_context = shared_context
    adapter._direct_memory = {"live": "【记得的事】\n· 一条记忆"}
    adapter._recent_replies = []

    block = adapter._dynamic_block("live")
    for expected in ("【刚才聊的】", "【记得的事】", "【弹幕】"):
        if expected not in block:
            failures.append(f"标准模式缺少应有块：{expected}")
    if "【别的平台刚聊过】" in block:
        failures.append("标准模式仍拼接了跨平台上下文")

    profile["value"] = "minimal"
    block = adapter._dynamic_block("live")
    for unwanted in ("【刚才聊的】", "【别的平台刚聊过】"):
        if unwanted in block:
            failures.append(f"精简模式仍拼接了冗余块：{unwanted}")
    for expected in ("【身份】", "【最近的对话，从旧到新】", "【记得的事】", "【弹幕】", "【屏幕】"):
        if expected not in block:
            failures.append(f"精简模式误删了必要块：{expected}")

    profile["value"] = "custom"
    block = adapter._dynamic_block("live")
    if "【刚才聊的】" not in block:
        failures.append("自定义模式不应强制删除小结")
    if "【别的平台刚聊过】" in block:
        failures.append("自定义模式仍拼接了跨平台上下文")
    if shared_calls:
        failures.append("直连不应读取跨平台对话")

    if failures:
        for item in failures:
            print("  [失败]", item)
        return 1
    print("上下文档位测试通过：精简去冗余 / 标准保持 / 自定义不强制删减")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
