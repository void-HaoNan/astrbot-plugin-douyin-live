"""把真正发给大模型的上下文落盘，供排查用（只写 data/ 下的一个 JSONL，自动截断）。

为什么需要：直连那条路自己拼 messages（system + 现场 + 用户这句），AstrBot 那条路
则是把现场拼进 message_str 再交给框架——两边的「实际上下文」在代码里分散着，
排查「模型为什么这么回」时只能靠猜。这里在发送前原样记一份。

文件：<中台 data>/llm_context_dump.jsonl，单行一条，超过 4 MB 轮转成 .1。
"""
from __future__ import annotations

import json
import os
import time

MAX_BYTES = 4 * 1024 * 1024


def _path() -> str:
    from plugin_state import DATA_DIR

    return os.path.join(DATA_DIR, "llm_context_dump.jsonl")


def dump(kind: str, channel: str, messages=None, text: str = "", extra: dict | None = None) -> None:
    """记一条。kind：direct / direct_tools / astrbot。"""
    try:
        path = _path()
        if os.path.isfile(path) and os.path.getsize(path) > MAX_BYTES:
            backup = path + ".1"
            if os.path.isfile(backup):
                os.remove(backup)
            os.replace(path, backup)
        row = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "kind": kind,
            "channel": channel,
            "messages": messages or [],
            "text": str(text or "")[:4000],
            "extra": extra or {},
        }
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - 记不上不能影响回话
        pass
