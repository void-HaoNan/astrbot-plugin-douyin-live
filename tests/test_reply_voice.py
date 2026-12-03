r"""回复方式测试（适配器侧）：直接验证当前 settings 注册表和播放分支。

跑法：
    python -X utf8 tests/test_reply_voice.py
"""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.join(os.path.dirname(HERE), "main.py")


def load_module():
    spec = importlib.util.spec_from_file_location("douyin_adapter_reply_test", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main() -> int:
    module = load_module()
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "douyin-live"))
    sys.modules.pop("lib", None)
    from lib import settings

    failures = []
    values = {}
    original_get = settings.get
    original_claim = module._speech_claim
    original_release = module._speech_release
    original_register = module.speech_queue._register_voice_pid
    original_popen = module.subprocess.Popen

    def fake_get(key):
        if key not in values:
            raise KeyError(key)
        return values[key]

    class FakeProc:
        pid = 12345

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    try:
        settings.get = fake_get
        module._speech_claim = lambda *_args, **_kwargs: True
        module._speech_release = lambda *_args, **_kwargs: None
        module.speech_queue._register_voice_pid = lambda *_args, **_kwargs: None

        with tempfile.TemporaryDirectory() as tmp:
            adapter = object.__new__(module.DouyinLiveAdapter)
            adapter.config = {"play_voice": True}
            adapter._play_proc = None
            adapter._stop_play = lambda: None
            adapter._report_speaking = lambda _on: None

            if adapter._reply_voice_enabled() is not True:
                failures.append("设置读不到时应按 play_voice=True 走语音")

            values["voice.reply"] = False
            if adapter._reply_voice_enabled() is not False:
                failures.append("voice.reply=false 时没进入文字模式")

            played = []
            wav = os.path.join(tmp, "a.wav")
            with open(wav, "wb") as handle:
                handle.write(b"RIFF")
            module.subprocess.Popen = lambda *a, **k: played.append(a) or FakeProc()
            adapter._play_file(wav)
            if played:
                failures.append("文字模式下还是调用了播放器")

            values["voice.reply"] = True
            played.clear()
            adapter._play_file(wav)
            if not played:
                failures.append("语音模式下没有调用播放器")

            del values["voice.reply"]
            if adapter._reply_voice_enabled() is not True:
                failures.append("设置读不到时没有兜底到语音")

            values["gift.thanks_voice"] = False
            if adapter._gift_voice_enabled() is not False:
                failures.append("gift.thanks_voice=false 后仍判为开")
    finally:
        settings.get = original_get
        module._speech_claim = original_claim
        module._speech_release = original_release
        module.speech_queue._register_voice_pid = original_register
        module.subprocess.Popen = original_popen

    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("回复方式测试通过：默认/语音/文字/读不到兜底/礼物开关，共 6 项")
    return 0


if __name__ == "__main__":
    sys.exit(main())
