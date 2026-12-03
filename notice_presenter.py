from __future__ import annotations

import bubble_policy


SILENT_KINDS = {"balance", "balance_refresh", "rate_limit", "balance_batch"}


def present(notice: dict, adapter=None) -> dict:
    text = str(notice.get("text") or "")
    result = {"chat": text, "bubble": text, "tts_calls": 0}
    if not text or adapter is None:
        return result
    kind = str(notice.get("kind") or "")
    adapter._log_chat("系统", text, "live", activity="system")
    adapter.write_caption(text, prio=bubble_policy.BUBBLE_REQUEST, ttl=8000, merge=False)
    if bool(notice.get("speak")) and kind not in SILENT_KINDS:
        adapter._speak_stream(text, "live", bubble=False)
        result["tts_calls"] = 1
    return result
