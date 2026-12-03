"""直播直连必须使用插件选择的 AstrBot 人设，不能静默退回短句。"""
from __future__ import annotations

import types
from unittest import mock

from test_context_profile import load_module


def main() -> int:
    module = load_module()
    import plugin_state
    import voice_direct

    failures = []
    configured = "蓝色大肥鱼·直播"
    prompt = "你是「魔芋」，这是完整的直播人设。"
    manager_calls = []

    class Manager:
        def get_persona_v3_by_id(self, persona_id):
            manager_calls.append(persona_id)
            return {"prompt": prompt}

    context = types.SimpleNamespace(
        persona_manager=Manager(),
        get_all_stars=lambda: [
            types.SimpleNamespace(
                name="astrbot_plugin_douyin_live",
                config={"interaction_persona": configured},
            )
        ],
    )
    adapter = object.__new__(module.DouyinLiveAdapter)
    adapter._astrbot_context = lambda: context
    actual = adapter._persona_text()
    if actual != prompt:
        failures.append(f"直连人设不是 AstrBot 正文：{actual!r}")
    if manager_calls != [configured]:
        failures.append(f"人设 id 读取错误：{manager_calls!r}")
    if hasattr(plugin_state, "PLUGIN_CONFIG"):
        failures.append("人设配置不应依赖模块级共享变量")

    adapter._astrbot_context = lambda: None
    with mock.patch.object(voice_direct.logger, "warning") as warning:
        fallback = adapter._persona_text()
        adapter._persona_text()
    if not fallback.startswith("你是直播间里的搭子"):
        failures.append("人设不可用时的兜底文本不正确")
    if warning.call_count != 1:
        failures.append(f"人设读取失败应只警告一次，实际 {warning.call_count} 次")

    if failures:
        for failure in failures:
            print(" -", failure)
        return 1
    print("直播人设测试通过：插件元数据、AstrBot Context、无 context 时单次告警")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
