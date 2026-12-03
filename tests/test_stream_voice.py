r"""流式语音测试（完全离线）：命令格式、文字模式静音、顺序播放。

跑法：
    python -X utf8 tests/test_stream_voice.py
"""
from __future__ import annotations

import importlib.util
import os
import queue
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.join(os.path.dirname(HERE), "main.py")


def load_module():
    spec = importlib.util.spec_from_file_location("douyin_adapter_stream_test", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main() -> int:
    module = load_module()
    failures = []
    calls = []

    class FakeProc:
        stdin = None
        pid = 12345

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def fake_popen(*args, **_kwargs):
        calls.append(list(args[0]) if args else [])
        return FakeProc()

    def isolate(adapter):
        adapter.config = {"ffplay_path": "ffplay", "volume": 35, "play_voice": True}
        adapter._play_proc = None
        adapter._tts_cache = {}
        adapter._reply_voice_enabled = lambda: True
        adapter._stop_play = lambda: None
        adapter._report_speaking = lambda _on: None
        adapter._show_reply_bubble = lambda *_args, **_kwargs: None
        adapter._log_chat = lambda *_args, **_kwargs: None
        adapter._clear_reply_bubble = lambda: None
        adapter._prefetch = lambda _text: None

    original_popen = module.subprocess.Popen
    original_claim = module.speech_queue._speech_claim
    original_release = module.speech_queue._speech_release
    original_register = module.speech_queue._register_voice_pid
    module.subprocess.Popen = fake_popen
    module.speech_queue._speech_claim = lambda *_args, **_kwargs: True
    module.speech_queue._speech_release = lambda *_args, **_kwargs: None
    module.speech_queue._register_voice_pid = lambda *_args, **_kwargs: None
    try:
        adapter = object.__new__(module.DouyinLiveAdapter)
        isolate(adapter)
        adapter._running = True
        adapter._speech_queue = queue.Queue(maxsize=3)
        played = []

        def fake_blocking(text, channel, bubble, bubble_prio=0):
            played.append((text, bubble_prio))

        adapter._play_stream_blocking = fake_blocking
        adapter._speak_stream("第一句", bubble_prio=1)
        adapter._speak_stream("第二句", bubble_prio=5)
        if calls:
            failures.append("入队阶段不应该直接起 ffplay")
        if adapter._speech_queue.qsize() != 2:
            failures.append(f"队列里应有 2 句，实际 {adapter._speech_queue.qsize()}")

        worker = threading.Thread(target=adapter._speech_worker, daemon=True)
        worker.start()
        deadline = time.time() + 3
        while time.time() < deadline and not adapter._speech_queue.empty():
            time.sleep(0.05)
        time.sleep(0.2)
        adapter._running = False
        if played != [("第一句", 1), ("第二句", 5)]:
            failures.append(f"播放顺序或气泡优先级不对：{played}")

        fresh = object.__new__(module.DouyinLiveAdapter)
        isolate(fresh)
        fresh._pump_tts = lambda *a, **k: None
        fresh._play_stream_blocking("第三句")
        if not calls:
            failures.append("阻塞播放没有起 ffplay")
        else:
            joined = " ".join(calls[-1])
            for need in ("-f s16le", "-ar 32000", "-ch_layout mono", "pipe:0"):
                if need not in joined:
                    failures.append(f"播放命令缺少 {need!r}: {joined}")

        adapter._running = True
        adapter._speech_queue = queue.Queue(maxsize=3)
        adapter._tts_cache = {}
        adapter._reply_voice_enabled = lambda: False
        adapter._speak_stream("不该说")
        if adapter._speech_queue.qsize() != 0:
            failures.append("文字模式还在入队")
    finally:
        module.subprocess.Popen = original_popen
        module.speech_queue._speech_claim = original_claim
        module.speech_queue._speech_release = original_release
        module.speech_queue._register_voice_pid = original_register

    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("流式语音测试通过：入队顺序 / 命令格式 / 文字模式静音")
    return 0


if __name__ == "__main__":
    sys.exit(main())
