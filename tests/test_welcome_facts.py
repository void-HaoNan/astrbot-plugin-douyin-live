"""欢迎与礼物提示只消费事件事实；全程假事件、假 TTS、假气泡。"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import queue
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
HUB = os.path.abspath(os.path.join(PLUGIN, "..", "..", "douyin-live"))
sys.path.insert(0, PLUGIN)
sys.path.insert(0, HUB)

astrbot = types.ModuleType("astrbot")
astrbot_api = types.ModuleType("astrbot.api")
astrbot_api.logger = types.SimpleNamespace(info=lambda *a, **k: None,
                                           warning=lambda *a, **k: None,
                                           debug=lambda *a, **k: None)
sys.modules.setdefault("astrbot", astrbot)
sys.modules.setdefault("astrbot.api", astrbot_api)
plugin_state = types.ModuleType("plugin_state")
plugin_state.BLOCKED_NAME_WORDS = ()
plugin_state.GIFT_FULL_WEIGHT = 50
plugin_state.MESSAGE_GAP = 0.0
plugin_state._as_int = lambda value, default=0: int(value or default)
plugin_state._emote_text = lambda text: text
sys.modules["plugin_state"] = plugin_state

from danmaku import DanmakuMixin


def adapter_methods(*names):
    """从生产类抽取待测方法，避免导入 AstrBot 或加载真实配置。"""
    tree = ast.parse(open(os.path.join(PLUGIN, "main.py"), encoding="utf-8").read())
    owner = next(node for node in tree.body
                 if isinstance(node, ast.ClassDef) and node.name == "DouyinLiveAdapter")
    wanted = [node for node in owner.body
              if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    missing = set(names) - {node.name for node in wanted}
    if missing:
        raise AssertionError(f"生产方法缺失：{sorted(missing)}")
    namespace = {
        "time": time,
        "asyncio": asyncio,
        "GIFT_FULL_WEIGHT": 50,
        "bubble_policy": types.SimpleNamespace(BUBBLE_GIFT=5, BUBBLE_WELCOME=1),
        "logger": astrbot_api.logger,
        "_setting_bool": lambda key, default: default,
    }
    module = ast.fix_missing_locations(ast.Module(body=[ast.ClassDef(
        name="FactsAdapter", bases=[], keywords=[], body=wanted, decorator_list=[])],
        type_ignores=[]))
    exec(compile(module, "main.py", "exec"), namespace)
    return namespace["FactsAdapter"]


FactsAdapter = adapter_methods(
    "_tts_name", "_local_pick", "_welcome_text", "_should_welcome", "welcome",
    "_gift_text", "_gift_thanks", "_queue_gift_thanks", "_gift_flush_later", "_flush_gift_thanks",
)


def speech_queue_adapter():
    tree = ast.parse(open(os.path.join(PLUGIN, "speech_queue.py"), encoding="utf-8").read())
    owner = next(node for node in tree.body
                 if isinstance(node, ast.ClassDef) and node.name == "SpeechMixin")
    method = next(node for node in owner.body
                  if isinstance(node, ast.FunctionDef) and node.name == "_speak_stream")
    namespace = {"time": time, "queue": queue, "threading": __import__("threading"),
                 "clean_tool_tags": lambda text: text, "_split_speech": lambda text: [text],
                 "logger": astrbot_api.logger}
    module = ast.fix_missing_locations(ast.Module(body=[ast.ClassDef(
        name="SpeechQueueAdapter", bases=[], keywords=[], body=[method], decorator_list=[])],
        type_ignores=[]))
    exec(compile(module, "speech_queue.py", "exec"), namespace)
    adapter = object.__new__(namespace["SpeechQueueAdapter"])
    adapter._reply_voice_enabled = lambda: True
    adapter._remember_spoken = lambda text: None
    adapter._speech_backlog = lambda: False
    adapter._speech_queue = queue.Queue()
    return adapter


def snapshot(**changes):
    value = {
        "known": True, "viewer_key": "bilibili:fake-viewer", "event_id": "evt-enter-1",
        "session_id": "session-fake", "accepted_enter": True, "duplicate_event": False,
        "is_first_visit": False, "visit_count_known": True, "visits": 3,
        "first_enter": 100.0, "last_enter": 200.0, "days": 2, "chat": 0,
        "gift_battery": 0, "songs": 0, "sings": 0, "score": 1.0, "name": "假观众",
    }
    value.update(changes)
    return value


class EnterAdapter(DanmakuMixin):
    def __init__(self):
        self.calls = []
        self.dedup_keys = []
        self._safe_name = lambda name: name

    def _should_welcome(self, nickname, window=300.0, uid="", **identity):
        self.dedup_keys.append(identity)
        return True

    async def welcome(self, nickname, uid="", **facts):
        self.calls.append((nickname, uid, facts))


class GiftEventAdapter(DanmakuMixin):
    def __init__(self):
        self.calls = []
        self._safe_name = lambda name: name

    async def _gift_thanks(self, nickname, gift, value, **facts):
        self.calls.append((nickname, gift, value, facts))


def make_facts_adapter():
    adapter = object.__new__(FactsAdapter)
    adapter._last_welcome = 0.0
    adapter._last_gift_thanks = 0.0
    adapter._busy_covering = lambda: False
    adapter._speech_backlog = lambda: False
    adapter._live_toggle = lambda key, default=True: True
    adapter._reply_voice_enabled = lambda: False
    adapter._gift_voice_enabled = lambda: False
    adapter._interaction_say = fail_model
    adapter.captions = []
    adapter.chats = []
    adapter.write_caption = lambda text, **kwargs: adapter.captions.append((text, kwargs))
    adapter._log_chat = lambda *args: adapter.chats.append(args)
    return adapter


async def fail_model(*args, **kwargs):
    raise AssertionError("欢迎/礼物/关注不得调用模型")


def enter_payload(facts):
    return {
        "type": "enter", "nickname": "假观众", "user_id": "fake-viewer",
        "source": "bilibili", "viewer_key": "bilibili:fake-viewer",
        "event_id": "evt-enter-1", "session_id": "session-fake", "affinity": facts,
    }


def main() -> int:
    failures = []

    def check(condition, message):
        if not condition:
            failures.append(message)

    parsed = DanmakuMixin._parse_event(enter_payload(snapshot()))
    check(parsed.get("session_id") == "session-fake", "进场解析丢 session_id")
    check(parsed.get("affinity", {}).get("visits") == 3, "进场解析丢 affinity 快照")

    forwarded = EnterAdapter()
    asyncio.run(forwarded._handle_payload(json.dumps(enter_payload(snapshot()), ensure_ascii=False)))
    check(len(forwarded.calls) == 1, "有效进场没有且只欢迎一次")
    if forwarded.calls:
        facts = forwarded.calls[0][2]
        for key, expected in (("source", "bilibili"), ("viewer_key", "bilibili:fake-viewer"),
                              ("event_id", "evt-enter-1"), ("session_id", "session-fake")):
            check(facts.get(key) == expected, f"欢迎没透传 {key}")
        check(facts.get("affinity", {}).get("event_id") == "evt-enter-1", "欢迎没透传 affinity")

    for label, changes in (("拒绝", {"accepted_enter": False}), ("重复", {"duplicate_event": True})):
        adapter = EnterAdapter()
        payload = enter_payload(snapshot(**changes))
        payload["event_id"] = "evt-" + label
        asyncio.run(adapter._handle_payload(json.dumps(payload, ensure_ascii=False)))
        check(not adapter.calls, f"{label}进场仍触发欢迎")

    write_failed = EnterAdapter()
    failed_payload = enter_payload(snapshot(known=False, accepted_enter=False,
                                            visit_count_known=False, visits=None))
    failed_payload["event_id"] = "evt-write-failed"
    asyncio.run(write_failed._handle_payload(json.dumps(failed_payload, ensure_ascii=False)))
    check(len(write_failed.calls) == 1, "known=false 写盘失败被误当成重复进场")

    dedup = make_facts_adapter()
    first_douyin = dedup._should_welcome("同名", uid="same-id", source="douyin",
                                         viewer_key="douyin:same-id")
    first_bili = dedup._should_welcome("同名", uid="same-id", source="bilibili",
                                       viewer_key="bilibili:same-id")
    repeated_bili = dedup._should_welcome("同名", uid="same-id", source="bilibili",
                                          viewer_key="bilibili:same-id")
    check(first_douyin and first_bili and not repeated_bili, "欢迎去重跨平台串档或同平台未去重")
    check(forwarded.dedup_keys and forwarded.dedup_keys[0].get("viewer_key") == "bilibili:fake-viewer",
          "enter 去重没有收到 viewer_key")

    with tempfile.TemporaryDirectory() as tmp:
        protected = os.path.join(tmp, "old-gifts.json")
        with open(protected, "w", encoding="utf-8") as handle:
            handle.write('{"旧昵称": 999}')
        before = open(protected, encoding="utf-8").read()

        first = make_facts_adapter()
        asyncio.run(first.welcome("新观众", "fake-new", affinity=snapshot(is_first_visit=True, visits=1)))
        check(first.captions and any(word in first.captions[0][0] for word in ("第一次", "新面孔", "头回", "眼生", "生面孔")),
              f"真实首次进场未使用首次文案：{first.captions}")

        for label, facts in (("次数不可信", snapshot(visit_count_known=False, visits=None)),
                             ("快照缺失", None), ("写盘失败", snapshot(accepted_enter=False)),
                             ("仅 visits=1", snapshot(is_first_visit=False, visits=1))):
            adapter = make_facts_adapter()
            asyncio.run(adapter.welcome("假观众", "fake-viewer", affinity=facts))
            text = adapter.captions[0][0] if adapter.captions else ""
            check(bool(text), f"{label}没有给出中性欢迎")
            check(not any(word in text for word in ("第一次", "新面孔", "头回", "眼生", "生面孔", "今天", "这两天")),
                  f"{label}编造了首次或日期事实：{text}")

        gift_adapter = make_facts_adapter()
        asyncio.run(gift_adapter._gift_thanks("假观众", "玫瑰", 50,
                                               affinity=snapshot(gift_battery=80)))
        check(gift_adapter.captions and "老朋友" in gift_adapter.captions[0][0]
              or gift_adapter.captions and "熟客" in gift_adapter.captions[0][0]
              or gift_adapter.captions and "记着你" in gift_adapter.captions[0][0],
              f"礼物感谢没有使用快照 gift_battery：{gift_adapter.captions}")
        check(open(protected, encoding="utf-8").read() == before, "礼物感谢改写了旧 JSON")

        async def distinct_gifters():
            adapter = make_facts_adapter()
            await adapter._queue_gift_thanks("同名", "玫瑰", 1,
                                             snapshot(viewer_key="douyin:user-a"))
            await adapter._queue_gift_thanks("同名", "玫瑰", 1,
                                             snapshot(viewer_key="douyin:user-b"))
            check(set(adapter._gift_pending) == {"douyin:user-a", "douyin:user-b"},
                  f"同名不同 UID 的礼物被合并：{list(adapter._gift_pending)}")
            await adapter._queue_gift_thanks("改名", "小心心", 1,
                                             snapshot(viewer_key="douyin:user-a"))
            check(adapter._gift_pending["douyin:user-a"].get("nickname") == "改名",
                  "礼物 slot 没保存当前昵称")
            for viewer_key in ("douyin:user-a", "douyin:user-b"):
                await adapter._flush_gift_thanks(viewer_key)
            check(len(adapter.captions) == 2, "稳定键 flush 没分别感谢两位观众")

        asyncio.run(distinct_gifters())
        gift_events = GiftEventAdapter()
        gift_payload = {"type": "gift", "nickname": "假观众", "user_id": "fake-viewer",
                        "source": "bilibili", "event_id": "evt-gift-1", "gift": "玫瑰",
                        "total_value": 1, "affinity": snapshot(gift_battery=80)}
        asyncio.run(gift_events._handle_payload(json.dumps(gift_payload, ensure_ascii=False)))
        check(gift_events.calls and gift_events.calls[0][3].get("affinity", {}).get("gift_battery") == 80,
              "礼物分支没透传 affinity")

    speech = speech_queue_adapter()
    speech._speak_stream("谢谢", "live", bubble=True, bubble_prio=5)
    queued = speech._speech_queue.get_nowait()
    check(queued.get("bubble_prio") == 5, "语音队列丢失礼物气泡优先级")

    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("欢迎事实测试通过：幂等门控、首次/中性文案、快照礼物累计、旧 JSON 只读")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
