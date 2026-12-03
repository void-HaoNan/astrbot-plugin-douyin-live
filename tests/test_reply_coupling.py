"""自动调频必须影响插件的实际上下文和回复句数。"""
from __future__ import annotations

import os
import sys
import tempfile
from unittest import mock

from test_context_profile import load_module


def main() -> int:
    module = load_module()
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "douyin-live"))
    sys.modules.pop("lib", None)
    from lib import reply_performance

    adapter = object.__new__(module.DouyinLiveAdapter)
    values = {"voice.context_profile": "full", "chat.auto_frequency": True}
    adapter._voice_setting = lambda key, default="": values.get(key, default)
    adapter._voice_context_lines = lambda: 8
    adapter._recent_lines = lambda _n: "主播：上一句"
    adapter._live_ctx = lambda _view: {"dialog_summary": "刚才的小结", "summary": "【弹幕】观众：你好"}
    adapter._shared_context = lambda _n: "[QQ] 其它平台的话"
    adapter._direct_memory = {}
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "settings.json"), "w", encoding="utf-8") as handle:
            handle.write('{"chat.frequency":"quiet"}')
        import plugin_state

        original_data_dir = plugin_state.DATA_DIR
        plugin_state.DATA_DIR = tmp
        try:
            with mock.patch.object(reply_performance, "effective",
                            return_value={"sentence_limit": 4, "context_profile": "minimal"}):
                if adapter._reply_sentence_limit() != 4:
                    failures.append("自动爱说时仍按手动安静档限制回复句数")
                block = adapter._dynamic_block("live")
                if "【刚才聊的】" in block or "【别的平台刚聊过】" in block:
                    failures.append("自动爱说时没有使用解析后的实际上下文档位")

            values["chat.auto_frequency"] = False
            values["voice.direct_context"] = 1
            if module.DouyinLiveAdapter._voice_context_lines(adapter) != 1:
                failures.append("最近对话最低 1 条被旧下限改成 5 条")

            import json
            import voice_direct

            chat_log = os.path.join(tmp, "chat.jsonl")
            with open(chat_log, "w", encoding="utf-8") as handle:
                for index in range(12):
                    handle.write(json.dumps({"role": "主播", "text": f"第{index}句"}) + "\n")
            old_log, old_events = voice_direct.CHAT_LOG, voice_direct.EVENTS_LOG
            voice_direct.CHAT_LOG = chat_log
            voice_direct.EVENTS_LOG = os.path.join(tmp, "no-events.jsonl")
            adapter._pending_query = ""
            try:
                actual = module.DouyinLiveAdapter._recent_lines(adapter, 5)
                if len(actual.splitlines()) > 5:
                    failures.append("最近对话条数超过所选预算")
            finally:
                voice_direct.CHAT_LOG, voice_direct.EVENTS_LOG = old_log, old_events
        finally:
            plugin_state.DATA_DIR = original_data_dir
    if failures:
        for item in failures:
            print("  [失败]", item)
        return 1
    print("插件回复耦合测试通过：自动调频同时控制上下文与回复句数")
    return 0


if __name__ == "__main__":
    sys.exit(main())
