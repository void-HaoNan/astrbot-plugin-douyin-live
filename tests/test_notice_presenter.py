from __future__ import annotations

import os
import sys

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PLUGIN)


class FakeAdapter:
    def __init__(self):
        self.chats = []
        self.bubbles = []
        self.spoken = []

    def _log_chat(self, name, text, channel, activity=""):
        self.chats.append((name, text, channel, activity))

    def write_caption(self, text, **kwargs):
        self.bubbles.append((text, kwargs))

    def _speak_stream(self, text, channel, bubble=False):
        self.spoken.append((text, channel, bubble))
        return True


def main() -> int:
    failures = []
    try:
        from notice_presenter import present
    except ImportError as error:
        print(f"FAIL 提示呈现器尚不可导入：{type(error).__name__}: {error}")
        return 1

    adapter = FakeAdapter()
    text = "剩余 2 次，另有 1 次正在排队"
    planned = present({"kind": "balance", "text": text, "speak": False})
    if planned != {"chat": text, "bubble": text, "tts_calls": 0}:
        failures.append(f"不传适配器时也应返回一致文本：{planned}")
    sent = present({"kind": "balance", "text": text, "speak": False}, adapter)
    if sent != {"chat": text, "bubble": text, "tts_calls": 0}:
        failures.append(f"余额查询的呈现结果不正确：{sent}")
    if adapter.chats != [("系统", text, "live", "system")] or len(adapter.bubbles) != 1:
        failures.append(f"同一 payload 应写对话栏和气泡，且显式标记 system：{adapter.chats} / {adapter.bubbles}")

    for kind in ("balance_refresh", "rate_limit", "balance_batch"):
        before = len(adapter.spoken)
        sent = present({"kind": kind, "text": kind, "speak": True}, adapter)
        if sent.get("tts_calls") != 0 or len(adapter.spoken) != before:
            failures.append(f"{kind} 即使收到错误 speak 标记也不得播报")

    sent = present({"kind": "accepted", "text": "已排队", "speak": True}, adapter)
    if sent.get("tts_calls") != 1 or len(adapter.spoken) != 1:
        failures.append(f"明确 speak=True 的提示应只调用一次语音：{sent} / {adapter.spoken}")

    empty = present({"kind": "accepted", "text": "", "speak": True}, adapter)
    if empty != {"chat": "", "bubble": "", "tts_calls": 0}:
        failures.append(f"空提示不应产生渠道调用：{empty}")

    for item in failures:
        print("FAIL", item)
    if failures:
        return 1
    print("提示呈现测试通过：对话栏与气泡一致，静音类型零 TTS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
