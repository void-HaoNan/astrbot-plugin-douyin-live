"""热重载主模块时，本插件的顶层同级模块也必须换成新代码。"""
from __future__ import annotations

import sys
import types

from test_context_profile import load_module


def main() -> int:
    stale = types.ModuleType("voice_direct")

    class StaleMixin:
        pass

    stale.VoiceDirectMixin = StaleMixin
    stale.__file__ = load_module.__globals__["PLUGIN"]
    previous = sys.modules.get("voice_direct")
    sys.modules["voice_direct"] = stale
    try:
        module = load_module()
        if module.VoiceDirectMixin is StaleMixin:
            print(" - 热重载仍引用旧的 voice_direct 模块")
            return 1
        if not hasattr(module.VoiceDirectMixin, "_persona_text"):
            print(" - 新同级模块没有加载人设实现")
            return 1
    finally:
        if previous is None:
            sys.modules.pop("voice_direct", None)
        else:
            sys.modules["voice_direct"] = previous
    print("同级模块热重载测试通过：旧 voice_direct 不会残留")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
