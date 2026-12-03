"""语音直连必须使用所选提供商的模型，不能沿用历史模型名。"""
from __future__ import annotations

import sys
from unittest import mock

from test_voice_direct_pool import _load


def main() -> int:
    module = _load()
    from pathlib import Path

    hub_source = Path(__file__).resolve().parents[3] / "douyin-live"
    sys.path.insert(0, str(hub_source))
    sys.modules.pop("lib", None)
    from lib import llm_pick

    values = {"voice.direct_provider": "chosen-provider", "llm.chat_provider": "text-provider",
              "voice.direct_model": "stale-model", "voice.direct_base": "https://stale.test",
              "voice.direct_key": "stale-key"}

    class Probe(module.VoiceDirectMixin):
        def _voice_setting(self, key, default=""):
            return values.get(key, default)

    selected = {"base": "https://chosen.test/v1", "key": "test", "model": "chosen-model"}
    with mock.patch.object(llm_pick, "conn", return_value=selected) as get_conn:
        result = Probe()._llm_conn()
    if result != ("https://chosen.test/v1", "test", "chosen-model"):
        print("失败：语音连接被历史字段覆盖：", result[0], result[2])
        return 1
    get_conn.assert_called_once_with("chosen-provider", "chat")
    print("语音直连模型选择测试通过：只使用所选提供商的完整连接")
    return 0


if __name__ == "__main__":
    sys.exit(main())
