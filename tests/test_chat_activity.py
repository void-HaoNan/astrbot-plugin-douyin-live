"""对话流水的 activity 字段：观众/主播=user、AI=assistant、系统=system。

旧调用可能不带 channel，也可能读取到没有 channel 的历史行；两种都要兼容。
全程用临时 chat_log，不碰真实 data 目录。
"""
from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
MAIN = os.path.join(PLUGIN, "main.py")
if PLUGIN not in sys.path:
    sys.path.insert(0, PLUGIN)

ALLOWED = {"user", "assistant", "system"}


def load_chat_writer(chat_log: str):
    """只抽取 _log_chat，避免导入 AstrBot 和读真实配置。"""
    tree = ast.parse(open(MAIN, encoding="utf-8").read())
    owner = next(node for node in tree.body
                 if isinstance(node, ast.ClassDef) and node.name == "DouyinLiveAdapter")
    method = next((node for node in owner.body
                   if isinstance(node, ast.FunctionDef) and node.name == "_log_chat"), None)
    if method is None:
        raise AssertionError("DouyinLiveAdapter 缺少 _log_chat")
    namespace = {
        "time": time,
        "json": json,
        "os": os,
        "logger": types.SimpleNamespace(warning=lambda *a, **k: None),
        "CHAT_LOG": chat_log,
    }
    module = ast.fix_missing_locations(ast.Module(
        body=[ast.ClassDef(name="ChatWriter", bases=[], keywords=[],
                           body=[method], decorator_list=[])], type_ignores=[]))
    exec(compile(module, "main.py", "exec"), namespace)
    return namespace["ChatWriter"]


def read_rows(path: str) -> list:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]
    except FileNotFoundError:
        return []


def row_for(rows: list, text: str) -> dict:
    for row in rows:
        if row.get("text") == text:
            return row
    return {}


def check_legacy_reader(tmp: str, failures: list) -> None:
    """插件自己的历史上下文读取器必须接受没有 channel 的旧行。"""
    try:
        import voice_direct
    except Exception as error:  # noqa: BLE001 - 缺 AstrBot 时说明原因
        failures.append(f"历史行兼容测试需要 AstrBot 解释器：{type(error).__name__}: {error}")
        return
    path = os.path.join(tmp, "legacy_chat.jsonl")
    rows = [
        {"role": "主播", "text": "旧行没有channel", "ts": 1},
        {"role": "观众甲", "text": "新行有活动字段", "channel": "live", "activity": "user", "ts": 2},
        {"role": "大肥鱼", "text": "AI回复不该进历史上下文", "channel": "live", "activity": "assistant", "ts": 3},
        {"role": "皓南电子", "text": "主播账号昵称", "channel": "mic", "activity": "user", "ts": 4},
        {"role": "系统", "text": "系统通知不该进历史", "channel": "live", "activity": "system", "ts": 5},
        {"role": "观众乙", "text": "@皓南电子 真都假都", "channel": "live", "activity": "user", "ts": 6},
        {"role": "", "text": "@大肥鱼 在吗", "channel": "live", "activity": "user", "ts": 7},
        {"role": "观众：丙|坏\n名", "text": "名字有分隔符", "channel": "live", "activity": "user", "ts": 8},
        {"role": "甲", "text": "相同话题", "channel": "live", "activity": "user", "ts": 9},
        {"role": "乙", "text": "相同话题", "channel": "live", "activity": "user", "ts": 10},
    ]
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    old_chat, old_events = voice_direct.CHAT_LOG, voice_direct.EVENTS_LOG
    voice_direct.CHAT_LOG = path
    voice_direct.EVENTS_LOG = os.path.join(tmp, "no_events.jsonl")
    try:
        mixin = object.__new__(voice_direct.VoiceDirectMixin)
        context = mixin._recent_lines(20)
    finally:
        voice_direct.CHAT_LOG, voice_direct.EVENTS_LOG = old_chat, old_events
    if "主播：旧行没有channel" not in context:
        failures.append(f"缺 channel 的旧行被读丢了：{context!r}")
    if "AI回复不该进历史上下文" in context or "系统通知不该进历史" in context:
        failures.append(f"AI 回复或系统通知被当成观众上下文：{context!r}")
    expected = (
        "观众甲：新行有活动字段",
        "主播：主播账号昵称",
        "观众乙（艾特 皓南电子）：@皓南电子 真都假都",
        "观众（艾特 大肥鱼）：@大肥鱼 在吗",
        "观众 丙 坏 名：名字有分隔符",
        "甲：相同话题",
        "乙：相同话题",
    )
    for text in expected:
        if text not in context:
            failures.append(f"身份或 @ 标注不正确：{text!r}；实际={context!r}")


def main() -> int:
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        chat_log = os.path.join(tmp, "chat_log.jsonl")
        try:
            writer = load_chat_writer(chat_log)
        except AssertionError as error:
            print(f"FAIL {error}")
            return 1
        adapter = object.__new__(writer)
        adapter._platform_cache = "douyin"
        adapter._platform_at = 0.0

        adapter._log_chat("米塔", "观众弹幕", "live")
        adapter._log_chat("主播", "主播语音", "mic")
        adapter._log_chat("大肥鱼", "AI 回复", "live")
        adapter._log_chat("系统", "系统通知", "live")
        adapter._log_chat("观众乙", "旧调用没带channel")
        adapter._log_chat("大肥鱼", "显式活动覆盖", "live", activity="system")

        rows = read_rows(chat_log)
        expected = {
            "观众弹幕": ("user", "live"),
            "主播语音": ("user", "mic"),
            "AI 回复": ("assistant", "live"),
            "系统通知": ("system", "live"),
            "旧调用没带channel": ("user", "live"),
            "显式活动覆盖": ("system", "live"),
        }
        for text, (activity, channel) in expected.items():
            row = row_for(rows, text)
            if not row:
                failures.append(f"没写进对话流水：{text}")
                continue
            if row.get("activity") != activity:
                failures.append(f"{text}: activity={row.get('activity')!r} 期望 {activity!r}")
            if row.get("activity") not in ALLOWED:
                failures.append(f"{text}: 非法 activity={row.get('activity')!r}")
            if row.get("channel") != channel:
                failures.append(f"{text}: channel={row.get('channel')!r} 期望 {channel!r}")
            if row.get("role") != ("观众乙" if text == "旧调用没带channel" else
                                   "大肥鱼" if text in ("AI 回复", "显式活动覆盖") else
                                   "米塔" if text == "观众弹幕" else
                                   "主播" if text == "主播语音" else "系统"):
                failures.append(f"{text}: role 被改动了：{row.get('role')!r}")

        check_legacy_reader(tmp, failures)

    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("对话活动字段测试通过：观众/主播=user、AI=assistant、系统=system、显式覆盖、旧行兼容")
    return 0


if __name__ == "__main__":
    sys.exit(main())
