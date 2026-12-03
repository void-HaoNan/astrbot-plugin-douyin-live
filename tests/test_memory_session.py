"""直连记忆的静态守门：会话号必须是 unified_msg_origin，且只在绕开 AstrBot 时写。

2026-11-13 实测：插件用自己拼的裸会话号（`live_room!直播间#douyin`）写会话，
而 livingmemory 召回按 `unified_msg_origin`（`直播间:GroupMessage:...`）查，
两套号互不相认，插件总结出来的 14 条记忆永远读不到。
2026-11-14 起：写记忆只在直连分支发生（走全链交给 livingmemory），号用 unified。
"""
import io
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "main.py")

failures = []


def check(name: str, ok: bool, detail: str = "") -> None:
    if not ok:
        failures.append(f"{name}：{detail}" if detail else name)


def main() -> int:
    text = io.open(SRC, encoding="utf-8").read()

    check("_memory_note 支持显式 session 参数",
          "async def _memory_note(self, nickname: str, text: str, role: str = \"user\"," in text)
    check("有按平台配置拼 unified 会话号的助手", "def _unified_session(" in text)
    check("记忆会话号用 _unified_session 算",
          "self._mem_session = self._unified_session(session_id)" in text)
    check("不直接拿 event.unified_msg_origin 当记忆会话号",
          "self._mem_session = str(event.unified_msg_origin)" not in text)
    check("不再把裸 session_id 写进 _mem_session",
          not re.search(r"self\._mem_session\s*=\s*session_id\b", text))

    # 直连分支必须显式传会话号，否则会落到默认 self._mem_session（可能是别的轮次）
    direct_calls = re.findall(r"_memory_note\(nickname, text, \"user\",\s*\n?\s*session=self\._mem_session\)", text)
    check("直连分支写用户消息时传了 session", len(direct_calls) >= 2,
          f"只找到 {len(direct_calls)} 处")

    check("助手回复只在直连会话里写",
          "direct_session = (getattr(self, \"_mem_direct\", {}) or {}).get(channel, \"\")" in text)

    check("总结游标用插件自己的键", "plugin_summarized_index" in text)
    check("没有和 livingmemory 抢 last_summarized_index",
          "last_summarized_index" not in text)

    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("直连记忆：会话号用 unified_msg_origin、只在直连分支写、游标独立，检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
