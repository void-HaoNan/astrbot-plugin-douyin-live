r"""语音路径测试：TTS 给的是 file:///C:/... 这种 URL，必须转成真实路径再判断。

跑法：
    & "C:\Users\21903\AppData\Roaming\uv\tools\astrbot\Scripts\python.exe" -X utf8 tests\test_voice_path.py
"""
from __future__ import annotations

import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.join(os.path.dirname(HERE), "main.py")


def main() -> int:
    spec = importlib.util.spec_from_file_location("douyin_adapter_voice_test", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    norm = module.DouyinLiveAdapter._normalize_path

    cases = {
        "file:///C:/Users/a/gsv_1.wav": "C:/Users/a/gsv_1.wav",
        "file:///C:/Users/a/b%20c.wav": "C:/Users/a/b c.wav",
        r"C:\Users\a\gsv_1.wav": r"C:\Users\a\gsv_1.wav",
        "/home/x/a.wav": "/home/x/a.wav",
        "": "",
    }
    failures = []
    for raw, expected in cases.items():
        got = norm(raw)
        if got != expected:
            failures.append(f"{raw!r} -> {got!r}，期望 {expected!r}")

    # 真实文件：TTS 生成的 wav 必须能被 isfile 认出来
    sample = r"C:\Users\21903\data\plugin_data\astrbot_plugin_GPT_SoVITS\audio"
    if os.path.isdir(sample):
        wavs = sorted(
            (os.path.join(sample, n) for n in os.listdir(sample) if n.endswith(".wav")),
            key=os.path.getmtime, reverse=True,
        )
        if wavs:
            url = "file:///" + wavs[0].replace("\\", "/")
            if not os.path.isfile(norm(url)):
                failures.append(f"真实文件转换后 isfile 失败：{url} -> {norm(url)}")

            # 真的走到播放这一步：ffplay 命令里必须是本地路径，不能是 file:// URL
            calls = []

            class _FakePopen:
                def __init__(self, *args, **kwargs):
                    calls.append(list(args[0]) if args else [])

                def poll(self):
                    return 0

            adapter = object.__new__(module.DouyinLiveAdapter)
            adapter.config = {"play_voice": True, "ffplay_path": "ffplay", "volume": 40}
            adapter._play_proc = None
            adapter._reply_voice_enabled = lambda: True
            adapter._report_speaking = lambda _on: None
            adapter._stop_play = lambda: None
            adapter._current_volume = lambda: 40
            original = module.subprocess.Popen
            original_claim = module._speech_claim
            original_release = module._speech_release
            module.subprocess.Popen = _FakePopen
            module._speech_claim = lambda *_args, **_kwargs: True
            module._speech_release = lambda *_args, **_kwargs: None
            try:
                adapter._play_file(url)
            finally:
                module.subprocess.Popen = original
                module._speech_claim = original_claim
                module._speech_release = original_release
            if not calls:
                failures.append("_play_file 没有调用播放器")
            else:
                command = calls[-1]
                if not any(c.replace("/", "\\").lower().endswith(".wav") for c in command):
                    failures.append(f"播放命令里没有 wav 路径：{command}")
                if any(str(c).startswith("file:") for c in command):
                    failures.append(f"播放命令里还带着 file:// URL：{command}")

    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("语音路径测试通过：5 个用例 + 真实文件 isfile")
    return 0


if __name__ == "__main__":
    sys.exit(main())
