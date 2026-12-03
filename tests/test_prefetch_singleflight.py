"""预合成在飞时，播放必须等同一个请求，不得重复合成。"""
from __future__ import annotations

import importlib.util
import os
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.join(os.path.dirname(HERE), "main.py")


def load_module():
    spec = importlib.util.spec_from_file_location("douyin_prefetch_singleflight_test", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main() -> int:
    module = load_module()
    adapter = object.__new__(module.DouyinLiveAdapter)
    adapter.config = {"ffplay_path": "ffplay", "play_voice": True}
    adapter._tts_cache = {}
    adapter._tts_inflight = set()
    adapter._tts_condition = threading.Condition()
    adapter._play_proc = None
    adapter._reply_voice_enabled = lambda: True
    adapter._stop_play = lambda: None
    adapter._report_speaking = lambda _on: None
    adapter._show_reply_bubble = lambda *_args, **_kwargs: None
    adapter._log_chat = lambda *_args, **_kwargs: None
    adapter._clear_reply_bubble = lambda: None
    adapter._amped = lambda data, _channel: data
    direct_calls = []
    adapter._pump_tts = lambda *args, **kwargs: direct_calls.append((args, kwargs))
    pcm = b"\x00\x00" * 320

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _size=-1):
            return pcm

    class FakeStdin:
        def __init__(self):
            self.data = bytearray()
            self.closed = False

        def write(self, data):
            self.data.extend(data)

        def close(self):
            self.closed = True

    class FakeProc:
        pid = 12345

        def __init__(self):
            self.stdin = FakeStdin()

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    original_urlopen = urllib.request.urlopen
    original_popen = module.speech_queue.subprocess.Popen
    original_claim = module.speech_queue._speech_claim
    original_release = module.speech_queue._speech_release
    original_register = module.speech_queue._register_voice_pid
    proc = FakeProc()

    def slow_tts(*_args, **_kwargs):
        time.sleep(0.6)
        return FakeResponse()

    try:
        urllib.request.urlopen = slow_tts
        module.speech_queue.subprocess.Popen = lambda *args, **kwargs: proc
        module.speech_queue._speech_claim = lambda *_args, **_kwargs: True
        module.speech_queue._speech_release = lambda *_args, **_kwargs: None
        module.speech_queue._register_voice_pid = lambda *_args, **_kwargs: None
        prefetch = threading.Thread(target=adapter._prefetch, args=("同一句话",), daemon=True)
        started = time.monotonic()
        prefetch.start()
        deadline = time.monotonic() + 1.0
        while "同一句话" not in adapter._tts_inflight and time.monotonic() < deadline:
            time.sleep(0.005)
        if "同一句话" not in adapter._tts_inflight:
            print("失败：预合成没有进入在飞状态")
            return 1
        adapter._play_stream_blocking("同一句话")
        elapsed = time.monotonic() - started
        prefetch.join(timeout=2)
        if direct_calls:
            print("失败：预合成尚未完成，播放又发起了一次直接合成")
            return 1
        if bytes(proc.stdin.data) != pcm:
            print("失败：播放的不是预合成结果")
            return 1
        if elapsed < 0.5:
            print(f"失败：没有等待预合成完成，耗时 {elapsed:.2f}s")
            return 1
    finally:
        urllib.request.urlopen = original_urlopen
        module.speech_queue.subprocess.Popen = original_popen
        module.speech_queue._speech_claim = original_claim
        module.speech_queue._speech_release = original_release
        module.speech_queue._register_voice_pid = original_register

    print("预合成单飞测试通过：同一请求只合成一次并复用音频")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
