"""插件的共享常量和可变状态：路径、模型名、礼物表。

P7 拆分产物（第 6 步）：原来都在 main.py 顶上。拆出去的模块（speech_queue 等）和
main.py 都从这里取，避免互相 import 成环。改这里的值等于改全局，注意别在别处再存一份。
"""
from __future__ import annotations

import logging
import os

from astrbot.api.event import AstrMessageEvent, MessageChain


def _resolve_data_dir() -> str:
    """中台的 data 目录在哪。

    优先级：
    1. 环境变量 PYMSS_DATA_DIR（中台/守护拉起的 AstrBot 会带）；
    2. 插件目录下的 hub_dir.txt（用户手动启动 AstrBot 时靠它；安装脚本会写）；
    3. 老机器上的写死路径（只做最后兜底）。

    为什么要有这一层：绿色版把整个包拷到任意目录，插件如果还写死源码树那份 data，
    控制台的对话面板读的是包内 data，两边永远对不上——直播间的弹幕就会「收进来了但面板空着」。
    """
    env = str(os.environ.get("PYMSS_DATA_DIR") or "").strip()
    if env and os.path.isdir(env):
        return env
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "hub_dir.txt"), "r", encoding="utf-8-sig") as handle:
            hub_root = handle.read().strip().strip('"')
        candidate = os.path.join(hub_root, "data")
        if hub_root and os.path.isdir(candidate):
            return candidate
    except OSError:
        pass
    # 不写死任何盘符/用户名：两处来源都没有时，退回插件目录下的 data\，并说清原因
    fallback = os.path.join(here, "data")
    logging.warning("[douyin_live] 没找到中台数据目录（PYMSS_DATA_DIR / hub_dir.txt 都没有），"
                    "先用插件目录：%s", fallback)
    return fallback


DATA_DIR = _resolve_data_dir()
PROJECT_ROOT = os.path.dirname(DATA_DIR)

SHARE_CONFIG = os.path.join(PROJECT_ROOT, "config.json")  # 和中台共用（llm_base / llm_key）


FIX_MODEL = "deepseek-flash"  # 纠错走非推理模型，快，也不浪费思考 token

class _NullBotApi:
    """给直播事件挂一个空 bot，天使之心拉 QQ 历史时直接返回空，不再刷报错。"""

    async def call_action(self, *_args, **_kwargs):
        return {"messages": []}


class _NullBot:
    api = _NullBotApi()


CHAT_LOG = os.path.join(DATA_DIR, "chat_log.jsonl")  # 对话面板读这个


EVENTS_LOG = os.path.join(DATA_DIR, "events.jsonl")  # 礼物等原始事件


MESSAGE_GAP = 0.4  # 每条弹幕之间留个间隔，避免连续消息被合并；原来 2 秒，直播太慢


BLOCKED_NAME_WORDS = (
    "爸爸", "爹", "妈妈", "娘", "爷爷", "奶奶", "外公", "外婆", "老丈人", "老公", "老婆",
    "媳妇", "哥哥", "姐姐", "弟弟", "妹妹", "儿子", "女儿", "孙子", "大爷", "大叔", "大妈",
    "傻逼", "煞笔", "沙比", "傻b", "sb", "废物", "垃圾", "贱", "婊", "骚", "操", "草泥马",
    "尼玛", "你妈", "妈的", "屌", "鸡巴", "阴茎", "阴道", "妓", "嫖", "强奸", "裸", "黄片",
    "性交", "做爱", "舔", "屁眼", "屎", "尿", "色情", "一夜情", "约炮", "畜生", "杂种", "王八",
)


GIFT_FULL_WEIGHT = 50  # 累计 50 抖币算“熟人”


class DouyinLiveEvent(AstrMessageEvent):
    """一条直播弹幕事件：回复交给适配器处理（播放语音 / 打印文本）。"""

    def __init__(self, message_str, message_obj, platform_meta, session_id, adapter):
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self._adapter = adapter

    async def send(self, message: MessageChain):
        await self._adapter.send_to_live(message, getattr(self, "channel", None))
        await super().send(message)

def _emote_text(text: str) -> str:
    """把弹幕里的表情代号补上含义，B站 和 抖音 走同一张表。

    平台发来的是 "[doge]" 这种代号，模型并不知道那是情绪；
    交给 lib/emotes.py 换成 "[doge→坏笑、调侃]"，认不出的原样保留。
    """
    try:
        import sys as _sys
        _root = PROJECT_ROOT
        if _root not in _sys.path:
            _sys.path.insert(0, _root)
        from lib import emotes as _emotes
        return _emotes.annotate(text)
    except Exception:
        return text


def _as_int(value, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default


