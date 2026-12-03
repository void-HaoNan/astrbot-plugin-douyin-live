"""直播间平台适配器（抖音 / B站 共用）：把直播弹幕当成 AstrBot 的一条普通消息。

思路：抖音弹幕进入 AstrBot 消息事件，对话由人格模型处理；点歌、唱歌与费用
统一由中台规则入口处理，插件只呈现中台通知，不让模型决定扣费。

这样平时不开播，这个平台禁用着，QQ 机器人照常跑；开播时打开它，
所有的消息处理和回复都走 AstrBot 现有那套，不用再维护第二套逻辑。

弹幕来源是直播中台 hub.py 的 WebSocket（ws://127.0.0.1:8897/ws），推送内容就是 events.jsonl 的原始行：
{"nickname","text","ts"}（弹幕）、{"type":"gift",...}（礼物）、{"type":"enter",...}（进场）。
旧的 relay.py（AI-Vtuber 的 {"Type","Data"} 格式）已作废，无法识别的输入直接忽略并限量记日志。
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import wave

from collections import deque

from astrbot.api import logger

# 同级模块用顶层名称导入；重载时只清掉本插件目录里的旧缓存，别影响其他插件。
_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
for _name, _module in list(sys.modules.items()):
    if "." in _name:
        continue
    _path = getattr(_module, "__file__", None)
    if _path and os.path.dirname(os.path.abspath(_path)) == _PLUGIN_DIR:
        sys.modules.pop(_name, None)

# 文本识别算法层：短语匹配 + 模糊匹配 + 拼音，取代散落的 in/text 判断
sys.path.insert(0, _PLUGIN_DIR)
import speech_queue
import prompt_contract
try:
    import matcher
except Exception as _matcher_error:  # 算法层缺依赖时退回旧逻辑，不让插件起不来
    matcher = None
    logger.warning("[douyin_live] 匹配算法层加载失败：%s", _matcher_error)
from plugin_state import FIX_MODEL, SHARE_CONFIG  # noqa: F401 - 旧引用继续可用
from mic_burst import (MIC_MAX_SPAN, MIC_REPLIES_PER_MINUTE, MIC_REPLY_COOLDOWN,
                       MIC_SILENCE_GAP, decide_flush, defer_reason, is_question,
                       merge_deferred, merge_mic_segments)
from speech_queue import SpeechMixin, _speech_claim, _speech_release, _voice_player
from voice_direct import VoiceDirectMixin
from danmaku import DanmakuMixin
import live_context_client
from plugin_state import (  # noqa: F401 - 其余共享常量继续从这里取
    BLOCKED_NAME_WORDS, CHAT_LOG, DATA_DIR, EVENTS_LOG,
    GIFT_FULL_WEIGHT, MESSAGE_GAP, PROJECT_ROOT,
    DouyinLiveEvent, _NullBot, _NullBotApi, _as_int, _emote_text)
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
import message_chain
from astrbot.api.message_components import Plain, Record
from astrbot.api.platform import (
    AstrBotMessage,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
    register_platform_adapter,
)
from astrbot.api.star import Context, Star, register





LAST_REPLY = {}
# 直播专用的 LLM 工具：AstrBot 的工具表是全局注册的，没有按平台过滤，
# 所以每次发 LLM 请求前，在非直播间的会话里把这几个工具摘掉（见 _hide_live_tools）。
LIVE_TOOL_NAMES = ("query_favor", "look_screen")

MODERATORS = set()  # 房管昵称：默认空；要用的在 AstrBot 插件配置里自己加
# 数据目录：跟着中台走（plugin_state.DATA_DIR 优先读 PYMSS_DATA_DIR）。
# 必须定义在下面这些路径常量之前——它们都用它拼。
LIVE_DATA_DIR = DATA_DIR
# 气泡兜底路径：config 里没填 caption_path 时写这里（以前这个名字没定义，写气泡会 NameError）
CAPTION_PATH = os.path.join(LIVE_DATA_DIR, "say.txt")
# 气泡优先级/时长：插件自带一份（中台 lib/policy.py 是唯一真相，两边要同步改）。
import bubble_policy

# 中台的 `lib` 包：设置注册表、直连提供商、表情表、说话频率、播放器路径都从它来。
# AstrBot 的解释器里 sys.path 上有 site-packages\win32，`import lib` 会先命中那个
# 命名空间包（不是我们的），8 处 `from lib import ...` 全部 ImportError——设置读不到、
# 直连拿不到连接，而且被 except 吞掉看不出原因（2026-11-12 实测：一天 86 次）。
# 所以这里先清掉外来的 lib，再把中台根目录插到最前面；同一次进程只做一次。
import sys as _sys

_HUB_ROOT = str(PROJECT_ROOT)
if _HUB_ROOT in _sys.path:
    _sys.path.remove(_HUB_ROOT)
_sys.path.insert(0, _HUB_ROOT)
_foreign = _sys.modules.get("lib")
if _foreign is not None and not getattr(_foreign, "__file__", None):
    for _name in [n for n in list(_sys.modules) if n == "lib" or n.startswith("lib.")]:
        del _sys.modules[_name]
    logger.info("[douyin_live] 外来的 lib 包已清掉（%s），改用中台的 %s",
                list(getattr(_foreign, "__path__", []) or [])[:1], _HUB_ROOT)
try:
    import lib  # noqa: E402,F401 - 只为确认这次解析到的是中台那份
    logger.info("[douyin_live] lib 包来自 %s", getattr(lib, "__file__", "?") or "?")
except Exception as _error:  # noqa: BLE001 - 导不进就照旧走各处兜底
    logger.warning("[douyin_live] 导入中台 lib 失败，各处会用兜底值：%s", str(_error)[:80])

# 控制台开关只有一个来源：中台设置注册表（data/settings.json）。
# 2026-11-12 起不再兼容老的单开关 JSON（那些文件已删除），读不到就按调用方给的默认值。
_MEM_STOP = set("我你他她它的了是吗呢吧啊呀在有就都也还和跟把被给说")


def _memory_salvage(content: str, current: str) -> str:
    """把一条记忆洗成能自然补一句的短句；不适合就返回空串。"""
    import re as _re

    text = str(content or "").strip()
    if not text or len(text) > 40:
        return ""
    if _re.search(r"\d{4}-\d{2}-\d{2}|\d+\s*(天|趟|条|次|个)", text):
        return ""

    def gram(src: str) -> set:
        return {src[index:index + 2] for index in range(len(src) - 1)
                if not (set(src[index:index + 2]) & _MEM_STOP)}

    return text if (gram(text) & gram(str(current or ""))) else ""


def _scene_state(scene: str, off_mark: str, empty_mark: str) -> str:
    """现场块的真实状态：有内容 / 没开 / 开了但没新画面。

    中台拼摘要时，没数据的位置也会留一个块（占位文案），所以不能靠"块在不在"判断。
    """
    text = str(scene or "")
    if off_mark in text:
        return "没开"
    if empty_mark in text:
        return "无新画面"
    return "有"


def _setting_bool(key: str, default: bool = False) -> bool:
    """读 settings.json；读不到用 default，并说清是哪个键读不到。"""
    try:
        from lib import settings

        return bool(settings.get(key))
    except Exception as error:  # noqa: BLE001 - 读不到就按默认，不能把插件搞崩
        logger.warning("[douyin_live] 读设置 %s 失败，按默认 %s：%s", key, default, str(error)[:80])
        return bool(default)

PET_API_VERSION = "1"  # 桌宠语音接口版本，桌宠大更新时对一下这个数
# 非直播平台（QQ 等）自动转语音的概率，沿用原来市场 TTS 插件的设置
QQ_TTS_PROB = 0.4
HUB_BASE = "http://127.0.0.1:8897"


def synthesize_wav(text: str) -> str:
    """从中台拿 PCM 流，包成 wav 文件：QQ 这类平台只能发文件，不能边收边播。"""
    body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"{HUB_BASE}/tts/stream", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=60) as response:
        pcm = response.read()
    if not pcm:
        raise RuntimeError("TTS 没有返回音频")
    path = os.path.join(tempfile.gettempdir(), f"tts_voice_{int(time.time() * 1000)}.wav")
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(32000)
        handle.writeframes(pcm)
    return path

# 这些词出现在昵称里就不念，直接换成“一位观众”
# 人多时的回复预算与评分门槛：随人流动态算，见 _dynamic_policy

DEFAULT_CONFIG = {
    "enable": False,
    "relay_url": "ws://127.0.0.1:8897/ws",
    "douyin_room_id": "",  # 留空：房间号由中台控制台填，插件不预设任何人的房间
    "capture_config_path": os.path.join(PROJECT_ROOT, "config.json"),
    "room_name": "直播间",
    "read_nickname": True,
    "play_voice": True,
    "ffplay_path": "ffplay",
    "volume": 40,
    "max_text_len": 120,
    "caption_path": os.path.join(os.path.expanduser("~"), "AppData", "Roaming",
                                "dsh-pet-bubble", "say.txt"),
    # 大肥鱼自己的抖音昵称：这些名字发的话不参与对话（逗号分隔）
    "self_names": "蓝色大肥鱼,大肥鱼",
    # 2026-11-03：独立模式。开播时不挂 QQ 平台，直播照样用 AstrBot 的人设/记忆/工具。
    "standalone_live": False,
}

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))


def _plugin_version() -> str:
    """自己的版本号：读 metadata.yaml 里那一行，读不到就返回空串。

    中台 /health 拿它判断「中台设置会不会被旧插件忽略」（PLUGIN_MIN_VERSION），
    而中台那份是内存里的：中台一重启就空，所以每次连上 /ws 都要报一次。
    """
    try:
        with open(os.path.join(PLUGIN_DIR, "metadata.yaml"), encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("version:"):
                    return line.split(":", 1)[1].strip()
    except OSError as error:
        logger.warning("[douyin_live] 读不到插件版本：%s", str(error)[:80])
    return ""






ADAPTER_REF = None   # 当前适配器实例，插件钩子要用它传渠道



def _hub_base_of(cfg) -> str:
    """从配置里的 relay_url 推出中台 HTTP 根地址（两个类共用一份）。"""
    try:
        url = str((cfg or {}).get("relay_url") or DEFAULT_CONFIG["relay_url"])
        parts = urllib.parse.urlparse(url)
        if parts.hostname:
            return f"http://{parts.hostname}:{parts.port or 8897}"
    except (ValueError, KeyError, TypeError):
        pass
    return "http://127.0.0.1:8897"


def _look_screen_http(base: str, reason: str) -> str:
    """同步要一张屏幕描述（截屏 + 视觉，十几秒），失败返回空串。

    两个调用方共用：适配器「合并回复前看一眼」，插件 look_screen 工具。
    """
    import json as _json
    import urllib.request as _req

    import time as _time

    payload = _json.dumps({"reason": reason}).encode("utf-8")
    # 视觉偶尔吐空（超时/被掐断）。空一次就再要一次，别直接把"看不见"丢给模型。
    for attempt in (1, 2):
        try:
            request = _req.Request(f"{base}/screen/look", data=payload,
                                   headers={"Content-Type": "application/json"})
            with _req.urlopen(request, timeout=45) as resp:
                data = _json.loads(resp.read().decode("utf-8"))
        except Exception as error:  # noqa: BLE001 - 看不了屏幕不该挡住回话
            logger.warning("[douyin_live] 看屏幕失败（第 %d 次）：%s", attempt, str(error)[:80])
            return ""
        text = str(data.get("text") or "").strip()
        if text:
            return text
        logger.info("[douyin_live] 看屏幕返回空（第 %d 次），%.1f 秒后重试", attempt, 0.8)
        _time.sleep(0.8)
    return ""


def _shared_context(limit: int = 12) -> str:
    """跨平台最近对话：从 AstrBot 的消息历史里取抖音和 QQ 的最近几条。"""
    import json as _json
    import sqlite3

    path = os.path.join(os.path.expanduser("~"), "data", "data_v4.db")
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
        rows = conn.execute(
            "SELECT platform_id, sender_name, content FROM platform_message_history "
            "ORDER BY id DESC LIMIT ?", (limit * 4,)).fetchall()
        conn.close()
    except Exception:
        return ""
    lines = []
    for platform, sender, content in reversed(rows):
        try:
            data = _json.loads(content)
        except Exception:
            continue
        if data.get("type") not in ("user", "bot"):
            continue
        texts = [seg.get("text") for seg in (data.get("message") or [])
                 if isinstance(seg, dict) and seg.get("text")]
        text = " ".join(str(part) for part in texts).strip()
        if "记忆提示" in text:
            # 好感度提示已经在对话里带过一次，跨平台同步时去掉，避免记忆重复记
            text = text.split("（记忆提示")[0].strip()
        if not text:
            continue
        tag = "直播间" if "抖音" in str(platform) else "QQ"
        lines.append(f"[{tag}] {sender}：{text[:70]}")
    return "\n".join(lines[-limit:])


@register_platform_adapter(
    "live_room",
    "直播间弹幕（抖音 / B站 通用，本地采集）",
    default_config_tmpl=DEFAULT_CONFIG,
    adapter_display_name="直播间",
)
class DouyinLiveAdapter(VoiceDirectMixin, SpeechMixin, DanmakuMixin, Platform):
    def __init__(self, platform_config: dict, platform_settings: dict, event_queue: asyncio.Queue):
        global ADAPTER_REF
        super().__init__(platform_config, event_queue)
        ADAPTER_REF = self
        self.config = {**DEFAULT_CONFIG, **(platform_config or {})}
        self.metadata = PlatformMetadata(
            name="live_room",
            description="直播间弹幕（抖音 / B站 通用，本地采集）",
            id=self.config.get("id", "douyin_live"),
        )
        self._task: asyncio.Task | None = None
        self._play_proc: subprocess.Popen | None = None
        self._running = False
        self._unparsed = 0
        # 队列放大到 8：以前 3 格，翻唱完一次补回三条就把后面的整句丢掉（语音没存住）
        self._speech_queue: queue.Queue = queue.Queue(maxsize=6)
        # 直连那一轮的记忆会话号（channel -> unified_msg_origin）：只有绕过 AstrBot
        # 的回合才由插件写记忆；走全链交给 livingmemory，避免同一条存两遍。
        self._mem_direct: dict[str, str] = {}
        # 直连那一轮召回的记忆块（channel -> 文本）：_dynamic_block 在 worker 线程里
        # 读它，所以由 async 入口预取好再写进去。
        self._direct_memory: dict[str, str] = {}
        self._tts_cache: dict[str, bytes] = {}
        self._tts_inflight: set[str] = set()
        self._tts_condition = threading.Condition()


    def sync_capture_config(self) -> None:
        """把平台设置里的房间号/音量写进采集的 config.json，避免两处配置打架。"""
        path = str(self.config.get("capture_config_path") or "")
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception:
            data = {}
        room = str(self.config.get("douyin_room_id") or "").strip()
        if room:
            data["douyin_room_id"] = room
        volume = self.config.get("volume")
        if isinstance(volume, (int, float)):
            data["play_volume"] = int(volume)
        try:
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
            logger.info("[douyin_live] 已同步房间号 %s 到采集配置", room or "-")
        except OSError as error:
            logger.warning("[douyin_live] 同步采集配置失败：%s", error)

    # ---------- 生命周期 ----------
    def meta(self) -> PlatformMetadata:
        return self.metadata

    async def run(self):
        self._running = True
        self._pending = []
        self._recent = []
        self._reply_ttl = 10000
        self.sync_capture_config()
        if self.config.get("standalone_live"):
            self._enter_standalone()
        logger.info("[douyin_live] 适配器启动，连接中继 %s", self.config.get("relay_url"))
        self.warm_tts()  # 把 TTS 叫醒，第一条回复不吃冷启动
        self._task = asyncio.create_task(self._listen_loop())
        asyncio.create_task(self.flush_pending())
        asyncio.create_task(self._live_notice_loop())
        # 不再自己总结弹幕：AstrBot 的会话历史里本来就有，重复做只是多花 token
        threading.Thread(target=self._speech_worker, daemon=True).start()

    def _enter_standalone(self) -> None:
        """独立模式：把 QQ 平台摘掉，只留直播间。工具脚本走 dashboard 接口，不重启 AstrBot。"""
        if getattr(self, "_standalone_done", False):
            return
        self._standalone_done = True

        def worker() -> None:
            script = r"D:\PYMSS-RVC\_tools\live_only.py"
            if not os.path.isfile(script):
                logger.warning("[douyin_live] 独立模式：找不到 %s，跳过", script)
                return
            try:
                result = subprocess.run([sys.executable, "-X", "utf8", script, "off"],
                                        capture_output=True, text=True, timeout=60,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                tail = (result.stdout or result.stderr or "").strip().splitlines()[-1:]
                logger.info("[douyin_live] 独立模式：已关闭 QQ 平台（%s）", " / ".join(tail) or "ok")
            except Exception as error:
                logger.warning("[douyin_live] 独立模式：关 QQ 平台失败：%s", str(error)[:80])

        threading.Thread(target=worker, daemon=True).start()
        logger.info("[douyin_live] 独立模式已开启：直播照常，QQ 机器人暂时不接消息")

    async def terminate(self):
        self._running = False
        if self._task:
            self._task.cancel()
        self._stop_play()
        logger.info("[douyin_live] 适配器已停止")

    # ---------- 收弹幕 ----------
    async def _listen_loop(self):
        import websockets

        url = str(self.config.get("relay_url") or DEFAULT_CONFIG["relay_url"])
        #: 重连退避：中台重启时会被反复打到，固定 5 秒会刷一堆「中继断开」；
        #: 连上并稳定 30 秒后归零，正常掉线仍然 2 秒就回来。
        delay = 2.0
        max_delay = 60.0
        while self._running:
            connected_at = 0.0
            try:
                async with websockets.connect(url, ping_interval=20) as ws:
                    logger.info("[douyin_live] 已连上弹幕中继 %s", url)
                    connected_at = time.monotonic()
                    # 连上就报版本（2026-11-12）：中台重启后它内存里那份是空的，
                    # 控制台会一直显示「未上报（插件过旧）」；报一次就对了。
                    try:
                        await ws.send(json.dumps({"type": "hello", "name": "douyin_live",
                                                  "version": _plugin_version()}))
                    except Exception as error:  # noqa: BLE001 - 上报失败不影响收弹幕
                        logger.warning("[douyin_live] 版本上报失败：%s", str(error)[:80])
                    async for raw in ws:
                        await self._handle_payload(raw)
            except asyncio.CancelledError:
                break
            except Exception as error:
                if connected_at and time.monotonic() - connected_at >= 30.0:
                    delay = 2.0
                logger.warning("[douyin_live] 中继断开（%s），%.0f 秒后重连", error, delay)
                await asyncio.sleep(delay)
                delay = min(max_delay, delay * 2)
                continue
            # 连接正常结束（对端主动关）也按退避走，别立刻重连打爆
            if connected_at and time.monotonic() - connected_at >= 30.0:
                delay = 2.0
            await asyncio.sleep(delay)
            delay = min(max_delay, delay * 2)








    def _dynamic_policy(self, rate: int) -> tuple[int, int]:
        """按当前人流算门槛和预算。

        2026-11-03 重做：人少全回；中等人流挑高分；人多只回「必须回」的，
        并且缓冲上限和合并条数一起收紧，不再堆一坨等着一次性念。
        """
        policy = self._traffic_policy(rate)
        return int(policy["threshold"]), int(policy["budget"])






    # 单独开会话：既要礼物盖得住成本，又要是真常来、分数够的人
    SESSION_SCORE = 200.0
    COST_PER_EXCHANGE = 0.01     # 六成上下文、缓存热时一轮约一分钱
    YUAN_PER_DIAMOND = 0.1       # 10 钻 ≈ 1 元
    SESSION_MIN_CHAT = 30        # 至少聊过 30 条，防止随手一送就占会话
    SESSION_ACTIVE_DAYS = 60     # 60 天内来过才算还在；超过 60 天的会话会被清理脚本删掉

    # 2026-11-02 用户决定：所有人共用直播间这一份记忆，熟人也不再单开会话，
    # 否则会话的作用域不同，又看不到公共回忆了。要恢复单开会话就把它改回 True。
    PER_USER_SESSIONS = False


    def commit_chat(self, nickname: str, text: str, room: str = "", channel: str = "live",
                    level: str = "", uid: str = "", affinity_score: float = 0.0,
                    affinity_chat: int = 0, affinity_gift: int = 0,
                    affinity_last: float = 0.0, source: str = "douyin",
                    context_hint: bool = True, rendered: bool = False,
                    batch: bool = False) -> None:
        """把一条消息送进 AstrBot（顺带带上当前屏幕在做什么）。channel 决定回话记到哪个面板。"""
        nickname = (nickname or "").strip() or ("主播" if channel == "mic" else "观众")
        raw_text = str(text or "")
        at_people = [] if batch else message_chain.mention_names(raw_text)
        # 消息链：先把「谁、哪个通道」标清楚，现场信息另起一段，
        # 不再塞进这句话的同一个括号里（docs/消息回复通用优化提示.md 第 1 层）
        # rendered=True：调用方已经只渲染过「原话」，后面附的是提示/现场块，别再整段渲染——
        # 否则原话被包第二遍身份前缀，现场块的【弹幕】【屏幕】还会被当成表情拆掉（2026-11-12 现场）
        if channel != "mic" and not self._turn_claim(text, channel):
            return
        if not getattr(self, "_turn", None):
            self._turn_begin("mic" if channel == "mic" else "danmaku", channel)
            self._scene_prefetch()
        if not rendered:
            text = message_chain.render_one(message_chain.make(
                "mic" if channel == "mic" else "danmaku", nickname, text, at=at_people))
        # 现场汇总：中台把最近弹幕、主播最后一句、屏幕、电脑声音合成一份，
        # 已经去过重、判过相关性、有长度上限。老中台没有这个接口时返回 None，退回老接口。
        # context_hint=True 表示调用方已经把现场写进 text 了（主播接话那条路），别再写一遍。
        live_ctx = self._live_ctx("mic" if channel == "mic" else "live") if context_hint else None
        summary = str((live_ctx or {}).get("summary") or "").strip()
        # 现场信息只有一种形态：中台给的固定四块（麦克风→弹幕→屏幕→电脑声音，
        # 没开也有占位）。插件不再自己拼「屏幕上：…」这些碎句，也不再加
        # 「判断这条…」之类的提示（2026-11-12 用户明确要求去掉多余提示）。
        if not self._qq_like():
            if live_ctx is not None and summary:
                pass                      # 现场只由 _dynamic_block 提供一份，避免重复
        elif live_ctx is not None and summary:
            pass                          # 同上：不重复注入
        # 渠道按提交顺序排队：主播的话进 mic，观众的话进 live，回哪条就取哪个。
        # 带上时间戳，太老的条目（模型没回）在取的时候丢掉，不会让后面整体错位。
        if not hasattr(self, "_reply_channels"):
            self._reply_channels = deque()
        self._reply_channels.append((channel, time.time()))
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE
        message.group_id = room or str(self.config.get("room_name") or "douyin_live")
        # 身份优先用抖音的真实 ID：改昵称也能认回同一个人，记忆才接得上
        message.sender = MessageMember(user_id=str(uid or nickname or "viewer"),
                                       nickname=nickname or "观众")
        message.self_id = "douyin_live"
        message.message_str = text
        message.message = [Plain(text=text)]
        message.raw_message = message
        # 主播和观众用两个会话：回复按会话号就能认回渠道，不再依赖队列顺序。
        base_session = f"live_room!{message.group_id}"
        session_id = base_session
        tag = "#bilibili" if source == "bilibili" else "#douyin"
        if channel == "live":
            # 观众：抖音 #douyin，B站 #bilibili
            session_id = base_session + tag
        if channel == "mic":
            # 麦克风也按平台分：主播对抖音说、对B站说是两份上下文
            # group_id 里有时候已经带了 #mic，别再拼第二个
            mic_base = base_session if base_session.endswith("#mic") else base_session + "#mic"
            session_id = mic_base + tag          # 主播单独一份，回复按会话号就能认回左栏
        # 先造事件：记忆要用 unified_msg_origin（livingmemory 召回就是按它查的），
        # 自己拼的裸会话号写进去没人读得到（2026-11-13 实测 14 条孤儿记忆）。
        event = DouyinLiveEvent(message.message_str, message, self.metadata, session_id, self)
        event.channel = channel       # mic=主播，live=观众
        event.bot = _NullBot()
        self._mem_session = self._unified_session(session_id)
        # 不要再按好感度给单个人开独立会话了：认人、认次数统一靠好感度提示带进消息，
        # 单开会话会让同一个观众的记忆裂成两套（2026-11-12 用户要求去掉）。

        # 记一份会话号到名字的映射，面板上的会话标题靠它（不然全显示「无标题对话」）
        try:
            names_path = os.path.join(LIVE_DATA_DIR, "session_names.json")
            names = {}
            if os.path.isfile(names_path):
                with open(names_path, "r", encoding="utf-8-sig") as handle:
                    names = json.load(handle) or {}
            names[session_id] = nickname or "观众"
            with open(names_path, "w", encoding="utf-8") as handle:
                json.dump(names, handle, ensure_ascii=False)
            # 顺手记 ID→昵称，补标题时按 ID 找得到人
            if uid:
                users_path = os.path.join(LIVE_DATA_DIR, "user_names.json")
                users = {}
                if os.path.isfile(users_path):
                    with open(users_path, "r", encoding="utf-8-sig") as handle:
                        users = json.load(handle) or {}
                users[str(uid)] = nickname or "观众"
                with open(users_path, "w", encoding="utf-8") as handle:
                    json.dump(users, handle, ensure_ascii=False)
            # 新会话才跑一次补标题脚本，省得手工挨个改
            known = getattr(self, "_known_sessions", None)
            if known is None:
                known = self._known_sessions = set()
            if session_id not in known:
                known.add(session_id)
                import subprocess as _sp
                _sp.Popen([sys.executable, r"D:\PYMSS-RVC\_tools\fill_conversation_titles.py"],
                          stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
                          creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass

        # 主播语音：直连模型流式生成，第一句一出来就开始合成，
        # 不等 AstrBot 出完整段。带工具意图（点歌/查歌/游戏状态/联网）时先走「直连工具」，
        # 工具关了或者那一轮没走通，再交回 AstrBot。
        # 弹幕也走直连（2026-11-13）：AstrBot 那条 p50 5.3 秒，直连 0.5 秒；
        # 由设置 danmaku.direct 控制，需要记忆/插件能力时关掉即可回退。
        wants_direct = channel == "mic" or self._danmaku_direct_enabled()
        if wants_direct and self._voice_direct_enabled():
            # 注意：这里拿到的是套过包装的话（「（昵称刚说）…（这是语音聊天，不要点歌…）」），
            # 包装里的「不要点歌/暂停/切歌」会命中工具正则，所以判断意图前必须先剥掉括号
            intent_text = self._voice_intent_text(text)
            wants_tool = bool(self.VOICE_DIRECT_BLOCK_RE.search(intent_text))
            if not wants_tool:
                # 走直连不经过 AstrBot：livingmemory 看不到这条消息，插件自己写。
                self._mem_direct[channel] = self._mem_session
                asyncio.create_task(self._memory_note(nickname, text, "user",
                                                      session=self._mem_session))
                # 上面已经往回复渠道队列压了一条，走直连不经过 AstrBot，
                # 必须把它弹掉，否则下一条 AstrBot 回复会认错渠道（气泡/面板错位）。
                self._drop_reply_channel()
                logger.info("[douyin_live] 直连回复（%s）：%s", channel, text[:40])
                asyncio.create_task(self._voice_direct_reply(text, nickname, channel))
                return
            if self._voice_tools_enabled():
                self._mem_direct[channel] = self._mem_session
                asyncio.create_task(self._memory_note(nickname, text, "user",
                                                      session=self._mem_session))
                self._drop_reply_channel()
                logger.info("[douyin_live] 语音直连带工具：%s", text[:40])
                asyncio.create_task(
                    self._voice_direct_tools_reply(text, nickname, channel, message, session_id))
                return
            logger.info("[douyin_live] 工具意图但直连工具是关的，交回 AstrBot：%s", text[:30])

        # 走到这里说明这轮交给 AstrBot 全链。全链的提示词由 AstrBot 自己拼，
        # 插不进 _dynamic_block（那只服务直连），所以现场必须在这里贴进消息体，
        # 否则模型完全看不到屏幕——实测「视觉日志有、模型说看不见」（2026-11-13）。
        # 2026-11-14：中台已经不再用「与这句无关就不展开」糊弄过去（改成直接给画面描述），
        # 这里原来的【屏幕实况】补偿逻辑随之删掉，别再维护一段死代码。

        if context_hint and summary:
            merged_text = f"{message.message_str}\n\n{summary}"
            message.message_str = merged_text
            message.message = [Plain(text=merged_text)]
            logger.info("[douyin_live] 现场已附在消息后：%d 字（%s）", len(summary),
                        "含屏幕" if "【屏幕】" in summary else "无屏幕块")

        # 走全链：这条消息由 livingmemory 自己写，插件不重复写一遍。
        try:
            import llm_dump

            llm_dump.dump("astrbot", channel, [], message.message_str,
                          {"session": self._mem_session})
        except Exception:  # noqa: BLE001 - 落盘失败不影响提交
            pass
        self.commit_event(event)

    def _live_ctx(self, view: str = "live") -> dict | None:
        """中台的现场汇总（弹幕 / 主播最后一句 / 屏幕 / 电脑声音）。

        view="live" 是观众那条会话的摘要（不放弹幕，避免和会话历史重复），
        view="mic" 是主播那条会话的摘要（带弹幕，主播 session 看不到观众说什么）。
        3 秒缓存：一条消息链路里屏幕、电脑声音、场景小结要好几次，只请求一次。
        老中台没这个接口（404）或连不上时返回 None，调用方一律退回原来的接口。
        """
        try:
            return live_context_client.get(self._hub_base(), view)
        except Exception as error:  # noqa: BLE001 - 取不到就当没有现场，不能因为中台异常就不回话
            logger.debug("[douyin_live] 取现场汇总失败：%s", str(error)[:60])
            return None

    def _danmaku_gap(self, base: float) -> float:
        """弹幕回复前真正的等待：主播正在说话就往后让几秒（降优先级，不是不回）。"""
        ctx = self._live_ctx()
        return live_context_client.danmaku_gap(base, bool(ctx and ctx.get("mic_active")))

    def _live_context_line(self, limit: int = 160) -> str:
        """给模型的现场附注：唯一来源是中台 `/context/live` 的摘要。"""
        ctx = self._live_ctx()
        if ctx is None:
            return ""
        return str(ctx.get("summary") or "").strip()[:limit]

    BALANCE_CACHE = {"at": 0.0, "value": None}

    def _official_balance(self) -> str:
        """查一次官方余额（五分钟缓存）。key 从 AstrBot 的 provider_sources 里读。"""
        import urllib.request as _req
        cached = self.BALANCE_CACHE
        if cached["value"] is not None and time.time() - cached["at"] < 300:
            return str(cached["value"])
        key = ""
        try:
            config_path = os.path.join(os.path.expanduser("~"), "data", "cmd_config.json")
            with open(config_path, "r", encoding="utf-8-sig") as handle:
                cfg = json.load(handle)
            for source in (cfg.get("provider_sources") or []):
                if "deepseek" in str(source.get("id") or "").lower():
                    raw = source.get("key")
                    key = str(raw[0]) if isinstance(raw, list) and raw else str(raw or "")
                    break
        except Exception:
            return ""
        if not key:
            return ""
        try:
            request = _req.Request("https://api.deepseek.com/user/balance",
                                   headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
            with _req.urlopen(request, timeout=8) as response:
                data = json.loads(response.read().decode("utf-8", "ignore"))
            infos = data.get("balance_infos") or []
            cny = next((item for item in infos if item.get("currency") == "CNY"), None) or (infos[0] if infos else {})
            balance = str(cny.get("total_balance") or "").strip()
        except Exception:
            balance = ""
        if balance:
            cached["value"] = balance
            cached["at"] = time.time()
        return balance

    # ---------- 记账：数字全部来自中台 /usage/*，这里只负责触发和弹气泡 ----------
    def _ledger(self):
        """HttpLedger 只认中台的记账服务，插件不再自己扫 provider_stats 算钱。

        以前插件按 lib/billing.PRICES 自己算一套，价目表一改就和状态栏对不上；
        中台不可用时宁可不出气泡（数不可信），也不退回自己算。
        """
        if getattr(self, "_ledger_obj", None) is None:
            try:
                import importlib
                import sys as _sys
                lib_dir = os.path.join(PROJECT_ROOT, "lib")
                if lib_dir not in _sys.path:
                    _sys.path.insert(0, lib_dir)
                # 热重载插件不会重载 lib 里的模块，改了算法必须手动 reload，否则跑的还是旧代码
                if "billing" in _sys.modules:
                    _billing = importlib.reload(_sys.modules["billing"])
                else:
                    import billing as _billing
                self._ledger_obj = _billing.HttpLedger(HUB_BASE)
            except Exception:
                try:
                    import sys as _sys
                    lib_dir = os.path.join(PROJECT_ROOT, "lib")
                    if lib_dir not in _sys.path:
                        _sys.path.insert(0, lib_dir)
                    import billing as _billing
                    self._ledger_obj = _billing.HttpLedger(HUB_BASE)
                except Exception as error:
                    logger.warning("[douyin_live] 记账模块加载失败：%s", str(error)[:60])
                    self._ledger_obj = False
        return self._ledger_obj or None

    def _show_bill(self, text: str) -> None:
        """把账挂到当前气泡上：不新开一个气泡去抢优先级，直接接在正在显示的那条后面。

        优先级算法（lib/policy.py）里，账属于系统级，最低；单开一个气泡会被回复/歌词顶掉，
        所以这里只在当前气泡还没过期时追一行，过期了就自己发一条系统级的。
        """
        path = str(self.config.get("caption_path") or "")
        if not path or not text:
            return
        try:
            with open(path, "r", encoding="utf-8-sig") as handle:
                current = json.load(handle)
        except Exception:
            current = {}
        prio = int(current.get("prio") or 0)
        fresh = time.time() - float(getattr(self, "_last_reply_at", 0) or 0) <= 8
        reply = str(getattr(self, "_last_reply_text", "") or "").strip()
        if current.get("text") and fresh and prio >= 3 and reply and str(current["text"]).startswith(reply[:10]):
            # 2026-11-12 修：以前直接把新账追加到当前气泡，但没清掉上一条账，
            # 两轮结算叠在一起就变成「回复 + 账 + 账」。这里只保留正文，账只留最新一条。
            base_lines = [ln for ln in str(current["text"]).splitlines()
                          if not ln.startswith(("本轮 ", "近 "))]
            merged = ("\n".join(base_lines).rstrip() + "\n" + text).strip()
            self.write_caption(merged, prio=prio, ttl=max(4500, int(current.get("ttl") or 4500)))
            return
        # 气泡已经被欢迎/歌词顶掉了：把刚那句回复和账一起再亮一下，账才看得见
        if reply:
            self.write_caption(reply + "\n" + text, prio=3, ttl=5000)
        else:
            self.write_caption(text, prio=0, ttl=6000)

    def _wait_usage_and_show(self, timeout: float = 20.0) -> None:
        """盯着用量表：AstrBot 一写进来就结算，立刻弹气泡。"""
        ledger = self._ledger()
        if ledger is None:
            return
        if str(self.config.get("usage_bubble", True)).lower() == "false":
            return
        # 一条回复只结一次账：send 可能被调两次（多段消息），上一轮还在跑、
        # 或者刚跑完不到窗口时间，都不要再来一轮。
        window = float(getattr(self, "_bill_window", 10.0) or 0.0)
        if getattr(self, "_bill_running", False):
            return
        if time.time() - float(getattr(self, "_bill_done_at", 0.0) or 0.0) < window:
            return
        self._bill_running = True
        show_delay = float(getattr(self, "_bill_show_delay", 1.6) or 0.0)
        verify_delay = float(getattr(self, "_bill_verify_delay", 1.0) or 0.0)

        def run() -> None:
            # 标记必须在 finally 里复位：以前只在超时那条路复位，
            # 第一条回复结算成功后标记一直挂着，第二条起就再也不结算了。
            try:
                started = time.time()
                first = True
                while time.time() - started < timeout:
                    if first:
                        logger.info("[douyin_live] 记账轮询 cursor=%s has=%s",
                                    getattr(ledger, "cursor", "?"), ledger.has_new_rows())
                        first = False
                    if ledger.has_new_rows():
                        try:
                            text = ledger.settle()
                            logger.info("[douyin_live] 记账结算 text=%r", str(text)[:60])
                        except Exception as error:
                            logger.warning("[douyin_live] 结算失败：%s", str(error)[:60])
                            return
                        if text:
                            # 语音那条路要等首包才写气泡，所以账写完还要回头确认没被顶掉
                            time.sleep(show_delay)
                            self._show_bill(text)
                            for _ in range(3):
                                time.sleep(verify_delay)
                                try:
                                    with open(self.config.get("caption_path"), "r", encoding="utf-8-sig") as handle:
                                        shown = str(json.load(handle).get("text") or "")
                                except Exception:
                                    shown = ""
                                if text in shown:
                                    break
                                self._show_bill(text)
                        return
                    time.sleep(0.5)
            finally:
                self._bill_running = False
                self._bill_done_at = time.time()

        threading.Thread(target=run, daemon=True).start()

    def _screen_on(self) -> bool:
        """屏幕识别开关：关着就一次都不许把画面描述塞进对话。"""
        return _setting_bool("screen.enabled", False)

    def _llm_call(self, system: str, user: str, max_tokens: int = 60) -> str:
        """调一次快模型，失败返回空串。"""
        try:
            with open(SHARE_CONFIG, "r", encoding="utf-8-sig") as handle:
                cfg = json.load(handle)
        except Exception:
            return ""
        key = str(cfg.get("llm_key") or "")
        if not key:
            return ""
        base = str(cfg.get("llm_base") or "https://api.deepseek.com/v1").rstrip("/")
        body = {"model": FIX_MODEL, "temperature": 0,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "max_tokens": max_tokens}
        try:
            request = urllib.request.Request(
                base + "/chat/completions", data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
                method="POST")
            with urllib.request.urlopen(request, timeout=6) as response:
                data = json.loads(response.read().decode("utf-8"))
            return (data["choices"][0]["message"].get("content") or "").strip()
        except Exception as error:
            logger.warning("[douyin_live] 快模型调用失败：%s", error)
            return ""

    def _desktop_state(self) -> tuple[str, float | None]:
        """电脑声音最近一句 + 多少秒前；没开、没数据或只是占位就返回 ("", None)。

        数据只从现场汇总（/context/live?view=mic）取，插件不另开接口。
        2026-11-13：这个方法以前根本不存在，`_classify_addressee` 调它必抛
        AttributeError，整条麦克风回复被吞掉，日志里只剩 asyncio 的
        "Task exception was never retrieved"。
        """
        ctx = self._live_ctx("mic") or {}
        text = str(ctx.get("desktop") or "").strip()
        if not text or text.startswith("（"):     # 占位：「（电脑声音没开）」
            return "", None
        try:
            age = ctx.get("desktop_age")
            return text, (float(age) if age is not None else None)
        except (TypeError, ValueError):
            return text, None

    def _classify_addressee(self, text: str) -> str:
        """让模型判断主播这句话是不是在跟大肥鱼说，判断不出来就按在跟它说。"""
        recent = list(getattr(self, "_recent_live", []))
        desktop, age = self._desktop_state()
        desktop_line = ""
        if desktop:
            # 现场汇总里没有时间戳时只报内容，别显示一个假的「0 秒前」
            desktop_line = (f"电脑里{age:.0f}秒前的声音：{desktop}\n" if age is not None
                            else f"电脑里在放：{desktop}\n")
        last_bot = (getattr(self, "_last_live", {}) or {}).get("reply", "") or ""
        scene = getattr(self, "_scene_summary", "")
        system = (
            "你在帮直播间的助手判断：主播这句话，是不是在跟助手（名字叫大肥鱼）说。"
            "只看上下文的指向，不要瞎猜。输出一行 JSON，格式："
            '{"target":"大肥鱼|观众|电脑里的人|自言自语","confidence":0到1,"reason":"不超过二十字"}。'
            "判断标准：叫大肥鱼、让助手做事、问助手、接着助手刚说的话往下说，target 填大肥鱼；"
            "点名某个观众、在回应弹幕，填观众；电脑里刚有人在说话、这句像在接那个人的话，填电脑里的人；"
            "纯念叨、没指向任何人，填自言自语。拿不准就把 confidence 填低。")
        user_lines = [f"主播刚说：{text}"]
        if recent:
            user_lines.append("最近弹幕：" + "；".join(recent[-5:]))
        if desktop_line:
            user_lines.append(desktop_line.strip())
        if last_bot:
            user_lines.append("助手刚回过：" + last_bot[:40])
        if scene:
            user_lines.append("直播间现状：" + scene[:40])
        answer = self._llm_call(system, "\n".join(user_lines), max_tokens=80)
        target, confidence = "", 0.0
        try:
            start, end = answer.find("{"), answer.rfind("}")
            data = json.loads(answer[start:end + 1]) if start >= 0 and end > start else {}
            target = str(data.get("target") or "").strip()
            confidence = float(data.get("confidence") or 0)
            reason = str(data.get("reason") or "").strip()
        except Exception:
            reason = ""
        if target not in ("大肥鱼", "观众", "电脑里的人", "自言自语"):
            # 模型没给出可解析的结果，别吞话
            logger.info("[douyin_live] 说话对象判断失败，按对大肥鱼处理：%s", answer[:40])
            return "大肥鱼"
        logger.info("[douyin_live] 判断对「%s」说（置信 %.2f，%s）：%s",
                    target, confidence, reason, text[:24])
        if target == "大肥鱼":
            return target
        # 不确定就不装没听见，直接回
        return target if confidence >= 0.7 else "大肥鱼"

    async def _refresh_scene_loop(self) -> None:
        """每隔一会儿把最近的弹幕、电脑声音、屏幕，压成一句话，供回话时参考。"""
        while self._running:
            await asyncio.sleep(25)
            # 中台的现场汇总已经合过四条输入（去重、判过相关性、有长度上限），
            # 直接用它当「直播间现状」；不再为了压小结多调一次模型。
            # 现场只有一个来源：/context/live。拿不到就这轮不更新小结
            ctx = await asyncio.to_thread(self._live_ctx)
            if ctx is None:
                continue
            summary = str(ctx.get("summary") or "").strip()
            if summary:
                self._scene_summary = summary[:60]

    def _mic_context_hint(self) -> str:
        """主播接话时补一份现场，但要**明确标出这些是别人说的**。

        以前直接把现场摘要塞进主播那句话的括号里（「（主播刚说）…（观众甲：本地部署）」），
        模型分不清谁说的，会把观众弹幕里的话题当成主播自己的话接下去
        （2026-11-10 用户反馈：弹幕里聊「本地部署」，被它扯到主播麦克风这边）。
        现在只用中台带标签的 lines，并把「谁说的」写在最前面。
        """
        ctx = self._live_ctx("mic")
        if ctx is None:
            return ""
        parts = []
        # 现场三块（弹幕 / 屏幕 / 电脑声音）——屏幕和电脑声音以前在这里被丢掉了，
        # 模型自然从来不会提屏幕内容（2026-11-12 用户反馈）
        summary = str(ctx.get("summary") or "").strip()
        if summary:
            parts.append(summary)
        lines = [str(line) for line in (ctx.get("lines") or []) if str(line).strip()]
        # 只要弹幕和系统信息；主播自己说的不重复带（会造成回声式误解）
        others = [line for line in lines
                  if line.startswith("弹幕") or line.startswith("系统")]
        if others:
            parts.append("【最近对话】\n" + "\n".join(others[-4:]))
        if not parts:
            return ""
        logger.info("[douyin_live] 主播线现场：屏幕=%s 电脑声音=%s 弹幕=%s",
                    "有" if "【屏幕】" in summary else "无",
                    "有" if "【电脑声音】" in summary else "无",
                    "有" if "【弹幕】" in summary else "无")
        return ("\n【以下是直播间现场和观众说的话，不是主播说的，不要当成主播原话】\n"
                + "\n".join(parts))


    def _voice_intent(self, text: str):
        """听出主播想干什么：点歌、唱歌、暂停、下一首、调音量。听不出来返回 None。"""
        body = text.strip("。！？!?，, ")
        if not body:
            return None
        describes = {"pause": "暂停播放", "resume": "继续播放", "skip": "换下一首",
                     "louder": "把音量调大", "quieter": "把音量调小"}
        if matcher:
            action, score = matcher.detect_action(body)
            if action in describes and score >= 80:
                return action, "", describes[action]
        else:
            for words, action, describe in (
                (("暂停",), "pause", "暂停播放"),
                (("继续", "接着放", "接着播"), "resume", "继续播放"),
                (("下一首", "切歌", "跳过", "别放了", "停一下"), "skip", "换下一首"),
                (("大声", "音量加", "响一点"), "louder", "把音量调大"),
                (("小声", "音量减", "轻一点", "安静"), "quieter", "把音量调小"),
            ):
                if any(word in body for word in words) and len(body) <= 8:
                    return action, "", describe
        if matcher:
            keyword = matcher.song_trigger(body) or ""
            song = matcher.extract_song(body)
            if song and not keyword:
                logger.info("[douyin_live] 没有点歌词，按聊天处理：%s", body[:30])
                return None
            if song == "":
                return "ask", "", "问一句想听什么歌"
            if song:
                keyword = matcher.song_trigger(body) or ""
                # 翻唱：触发词可能是「翻唱」（不以「唱」开头），单独算一类
                wants_cover = (keyword.startswith(("唱", "翻唱"))
                               or ("唱" in body and "歌" in body and not keyword.startswith("放")))
                return ("cover" if wants_cover else "submit"), song, (
                    f"唱《{song}》" if wants_cover else f"放《{song}》")
        match = re.match(r"^(?:帮我|给我|麻烦你?|再)?\s*(点歌|点一首|点首|放一首|放首|放一下|放|来一首|来首|唱一首|唱首|唱)\s*[：:，,]?\s*(.+)$", body)
        if match:
            keyword, song = match.group(1), match.group(2).strip()
            if song in ("首歌", "首", "歌", "一首歌", "个歌", "歌呗", "歌吧"):
                return "ask", "", "问一句想听什么歌"
            if not self._looks_like_song(song):
                logger.info("[douyin_live] 不像歌名，按聊天处理：%s", song[:20])
                return None
            mode = "cover" if "唱" in keyword else "original"
            return ("cover" if mode == "cover" else "submit"), song, (f"唱《{song}》" if mode == "cover" else f"放《{song}》")
        return None

    @staticmethod
    def _looks_like_song(song: str) -> bool:
        """歌名不会太长、不带句末标点，也不该是随口一句话。"""
        if matcher:
            return matcher.looks_like_song(song)
        name = song.strip("《》 ")
        if not name or len(name) > 12:
            return False
        if re.search(r"[，。？！、,.?!；;：:]", name):
            return False
        noise = ("bug", "修", "现在", "刚才", "昨晚", "今天", "正常", "什么", "怎么", "为什么",
                 "一句", "两句", "听听", "声音", "知道", "不是", "有", "没", "吗", "呢", "吧", "得", "了",
                 "我", "你", "他", "她", "它")
        lowered = name.lower()
        return not any(word in lowered for word in noise)

    def _resolve_song_name(self, raw: str) -> str:
        """语音识别容易把歌名听成同音字，用网易云搜索候选 + 模型挑一次，尽量对上真歌名。"""
        name = (raw or "").strip("《》 ")
        if not name:
            return raw
        try:
            with open(SHARE_CONFIG, "r", encoding="utf-8-sig") as handle:
                share = json.load(handle)
            base = str(share.get("netease_api") or "http://127.0.0.1:3003").rstrip("/")
        except Exception:
            base = "http://127.0.0.1:3003"
        try:
            query = urllib.parse.quote(name)
            with urllib.request.urlopen(f"{base}/cloudsearch?keywords={query}&limit=10",
                                        timeout=5) as response:
                data = json.loads(response.read().decode("utf-8"))
            songs = ((data.get("result") or {}).get("songs") or [])
        except Exception as error:
            logger.warning("[douyin_live] 点歌纠错搜索失败，用原词：%s", error)
            return name
        candidates = []
        for song in songs[:10]:
            title = str(song.get("name") or "").strip()
            if not title:
                continue
            artists = "/".join(str(a.get("name") or "") for a in (song.get("ar") or [])[:1])
            candidates.append((title, artists))
        if not candidates:
            return name
        titles = [item[0] for item in candidates]
        if name in titles:
            return name
        listing = "；".join(f"{title}（{artist}）" if artist else title for title, artist in candidates)
        answer = self._llm_call(
            "用户用语音点歌，识别结果里可能有同音错字。下面是音乐库真实存在的候选歌名，"
            "挑最可能是他想点的那首，只输出歌名原文；都不像就只输出 NONE。",
            f"用户说：{name}\n候选项：{listing}", max_tokens=20)
        def clean(title: str) -> str:
            # 歌名后面常带「（某剧主题曲）」这类后缀，点歌时去掉
            return re.sub(r"[（(][^）)]*[）)]", "", title).strip() or title

        for title, _artist in candidates:
            if answer and title in answer:
                picked = clean(title)
                if picked != name:
                    logger.info("[douyin_live] 点歌纠错：%s -> %s", name, picked)
                return picked
        best, score = matcher.best_song(name, titles, threshold=60.0) if matcher else (None, 0.0)
        if best:
            logger.info("[douyin_live] 点歌纠错（相似 %.1f）：%s -> %s", score, name, best)
            return best
        return name

    async def _run_voice_intent(self, action: str, arg: str, describe: str,
                                text: str = "") -> bool:
        """直接调中台接口执行，执行完让模型补一句确认。"""
        def call(path: str, payload=None) -> dict | None:
            """成功返回响应 dict（没有 body 就返回 {}），失败返回 None。"""
            try:
                data = json.dumps(payload).encode("utf-8") if payload is not None else b"{}"
                request = urllib.request.Request(
                    f"{self._hub_base()}{path}", data=data,
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(request, timeout=8) as response:
                    raw = response.read().decode("utf-8", "ignore")
                try:
                    parsed = json.loads(raw) if raw.strip() else {}
                except (ValueError, TypeError):
                    parsed = {}
                return parsed if isinstance(parsed, dict) else {}
            except Exception as error:
                logger.warning("[douyin_live] 执行语音指令失败 %s：%s", path, error)
                return None

        ok = False
        if action == "ask":
            self.commit_chat("主播", "（主播想点歌但没说歌名，问一句想听什么）",
                             str(self.config.get("room_name") or "直播间"), "mic")
            return True
        if action in ("submit", "cover"):
            resolved = await asyncio.to_thread(self._resolve_song_name, arg)
            if resolved and resolved != arg:
                describe = describe.replace(arg, resolved)
            # 2026-11-09：三个入口统一走点歌网关 /song/request，判断在 lib/song_intent 那一份；
            # 这里不再自带词表（原来「想听晴天」会被自己的词表拦掉，中台却认）。
            result = call("/song/request", {"song": resolved, "user": "主播", "source": "douyin",
                                            "priority": 900 if action == "cover" else 0,
                                            "mode": action, "text": text})
            ok = result is not None
            # 没装 RVC / 游戏模式：中台把唱歌退回放原曲了，话也得跟着改口
            if ok and isinstance(result, dict) and result.get("fallback"):
                logger.info("[douyin_live] 唱歌退回放原曲：%s（%s）",
                            resolved, result.get("fallback_reason") or "")
                describe = f"放《{resolved}》（没装 RVC，放原曲）"
        elif action in ("pause", "resume", "skip"):
            ok = call("/" + action)
        elif action == "louder" or action == "quieter":
            try:
                with urllib.request.urlopen(f"{self._hub_base()}/volume", timeout=3) as response:
                    current = float(json.loads(response.read().decode("utf-8")).get("volume", 0.7))
            except Exception:
                current = 0.7
            target = max(0.0, min(1.0, current + (0.1 if action == "louder" else -0.1)))
            ok = call("/volume", {"value": target})
        if not ok:
            return False
        logger.info("[douyin_live] 语音指令已执行：%s", describe)
        self.commit_chat("主播", f"（主播让你{describe}，已经做了，简短确认一句）",
                         str(self.config.get("room_name") or "直播间"), "mic")
        return True


    def _looks_like_echo(self, text: str) -> bool:
        """全双工下麦克风会听到自己的声音，用刚说过的话做相似度过滤。"""
        now = time.time()
        history = getattr(self, "_spoken_history", None)
        if not history:
            return False
        samples = set(text)
        for at, spoken in list(history):
            if now - at > 8:
                history.remove((at, spoken))
                continue
            if not spoken:
                continue
            overlap = len(samples & set(spoken)) / max(1, len(samples))
            if overlap >= 0.6:
                return True
        return False


    def _mic_commands_enabled(self) -> bool:
        """麦克风要不要做命令识别。默认关：只聊天，避免「唱」字被误判成点歌。"""
        try:
            return bool(self.config.get("mic_commands", False))
        except Exception:
            return False

    def _mic_reply_all(self) -> bool:
        """控制台「回复所有语音」打开时，主播说的每句都回，不再只看有没有叫名字。"""
        return _setting_bool("mic.reply_all", True)

    def _mic_should_reply(self, text: str) -> bool:
        """「全部回复」关掉时，只有明确在叫它才回。

        以前这里还放了「问句 / 刚聊过 20 秒内的短句」这些口子，结果主播自己
        嘀咕、跟别人说话也会被接一句，看上去像开关没生效。现在收紧成：
        名字/称呼命中，或者句首是明确的指令词（点歌、暂停这种），才接。
        """
        if matcher is None:
            return False
        try:
            if matcher.mentions_self(text):
                return True
            action, score = matcher.detect_action(text)
            return bool(action) and score >= 90
        except Exception:
            return False

    async def _handle_mic(self, nickname: str, content: str) -> None:
        """主播对着麦克风说话：不走弹幕筛选，马上回；忙的时候排队，优先级最高。"""
        cleaned = self._clean_speech(content)
        if not cleaned:
            return
        if self._looks_like_echo(cleaned):
            logger.info("[douyin_live] 这句像是自己刚说的回声，忽略：%s", cleaned[:20])
            return
        cleaned = await asyncio.to_thread(self._fix_speech, cleaned)
        self._last_mic = cleaned
        self._log_chat(nickname, cleaned, "mic", self._current_platform())
        if self._mic_commands_enabled():
            intent = self._voice_intent(cleaned)
            if intent and await self._run_voice_intent(*intent, text=cleaned):
                return
        if not self._mic_reply_all() and not self._mic_should_reply(cleaned):
            logger.info("[douyin_live] 这句没在叫它，不接：%s", cleaned[:24])
            return
        # 不马上回：先攒着，等对方停顿下来（一句话可能被 ASR 切成好几段）
        self._mic_burst_add(nickname, cleaned)
        logger.info("[douyin_live] 主播说（攒着等说完）：%s", cleaned[:40])

    def _mic_burst_add(self, nickname: str, text: str) -> None:
        """收一段麦克风文字，必要时起一个「等停顿」的任务。"""
        now = time.time()
        burst = getattr(self, "_mic_burst", None)
        if not burst or now - float(burst.get("last") or 0) > MIC_MAX_SPAN:
            burst = {"segments": [], "first": now, "last": now, "nickname": nickname,
                     "task": None}
            self._mic_burst = burst
        burst["segments"].append(text)
        burst["last"] = now
        burst["nickname"] = nickname
        task = burst.get("task")
        if task is None or task.done():
            burst["task"] = asyncio.create_task(self._mic_burst_flush())

    def _mic_limits(self) -> tuple:
        """被动麦克风回复的最终额度与冷却：只认 reply_performance 的解析结果。

        说话频率只由 reply_performance 折算一次；这里再乘/除 speech_pace
        会把 per_minute 和 cooldown 同时收紧，形成双重限流（M6 修复）。
        """
        try:
            from lib import reply_performance

            state = reply_performance.effective()
            per_minute = state.get("mic_per_minute")
            cooldown = state.get("mic_cooldown")
            return (max(1, int(per_minute if per_minute is not None else 6)),
                    max(0.0, float(cooldown if cooldown is not None else 8.0)))
        except Exception:  # noqa: BLE001 - 读不到就按设置默认，不静默关闭回复
            return (max(1, _mic_param("mic.reply_per_minute", 6, int)),
                    max(0.0, _mic_param("mic.reply_cooldown", 8.0)))

    async def _mic_burst_flush(self) -> None:
        """等到停顿够久（或攒太久）就把这几段合并，交给模型回一句。"""
        burst = getattr(self, "_mic_burst", None)
        if not burst:
            return
        while True:
            await asyncio.sleep(0.3)
            verdict = decide_flush(time.time(), float(burst.get("first") or 0),
                                   float(burst.get("last") or 0),
                                   silence_gap=_mic_param("mic.burst_silence", 2.5),
                                   max_span=_mic_param("mic.max_span", 12.0))
            if verdict != "wait":
                break
        segments = list(burst.get("segments") or [])
        nickname = str(burst.get("nickname") or "主播")
        if getattr(self, "_mic_burst", None) is burst:
            self._mic_burst = None
        if not segments:
            return
        merged = merge_mic_segments(segments)
        history = [t for t in getattr(self, "_mic_reply_times", [])
                   if time.time() - t < 60.0]
        self._mic_reply_times = history
        per_minute, cooldown = self._mic_limits()
        cap = max(1, _mic_param("mic.reply_cap", 2, int))
        queue_len = self._speech_queue.qsize() if self._speech_queue is not None else 0
        reason = defer_reason(
            queue_len=queue_len, cap=cap, replies_60s=len(history), per_minute=per_minute,
            gap=time.time() - float(getattr(self, "_last_mic_reply", 0) or 0),
            cooldown=cooldown)
        if reason:
            # 以前这三种情况直接丢弃；现在先攒着，等额度/队列恢复后合并回一句
            self._mic_defer(nickname, merged, len(segments), reason)
            return
        if is_question(merged):
            logger.info("[douyin_live] 这句是问句，优先回：%s", merged[:30])
        logger.info("[douyin_live] 主播种说完了，%d 段合并：%s", len(segments), merged[:50])
        await self._reply_to_mic(nickname, merged, len(segments))

    def _mic_defer(self, nickname: str, merged: str, segments: int, reason: str) -> None:
        """额度不够先攒着，不丢消息：等额度恢复/队列空了再合并回一句（最多等 90 秒）。"""
        pending = list(getattr(self, "_mic_pending", []))
        pending.append(merged)
        self._mic_pending = pending[-8:]
        self._mic_defer_nickname = nickname
        logger.info("[douyin_live] 麦克风回复先攒着（%s），已攒 %d 段：%s",
                    reason, len(self._mic_pending), merged[:30])
        task = getattr(self, "_mic_defer_task", None)
        if task is None or task.done():
            self._mic_defer_task = asyncio.create_task(self._mic_deferred_flush())

    async def _mic_deferred_flush(self) -> None:
        """等额度恢复，把攒着的几段合成一条回出去；90 秒还没额度才放弃。"""
        deadline = time.time() + 90
        while time.time() < deadline:
            await asyncio.sleep(1.0)
            history = [t for t in getattr(self, "_mic_reply_times", [])
                       if time.time() - t < 60.0]
            self._mic_reply_times = history
            per_minute, cooldown = self._mic_limits()
            cap = max(1, _mic_param("mic.reply_cap", 2, int))
            queue_len = self._speech_queue.qsize() if self._speech_queue is not None else 0
            if defer_reason(queue_len=queue_len, cap=cap, replies_60s=len(history),
                            per_minute=per_minute,
                            gap=time.time() - float(getattr(self, "_last_mic_reply", 0) or 0),
                            cooldown=cooldown):
                continue
            pending = list(getattr(self, "_mic_pending", []))
            self._mic_pending = []
            if not pending:
                return
            merged = merge_deferred(pending)
            nickname = str(getattr(self, "_mic_defer_nickname", "主播"))
            logger.info("[douyin_live] 额度恢复，把攒着的 %d 段合成回：%s",
                        len(pending), merged[:40])
            await self._reply_to_mic(nickname, merged, len(pending))
            return
        pending = list(getattr(self, "_mic_pending", []))
        self._mic_pending = []
        if pending:
            logger.warning("[douyin_live] 麦克风回复等了 90 秒还没额度，放弃 %d 段：%s",
                           len(pending), merge_deferred(pending)[:40])



    def _astrbot_context(self):
        """AstrBot 的全局 Context。

        这个插件是 Platform（不是 Star），基类没有 self.context；以前代码里写
        self.context 全是 AttributeError，通知一直发不出去。StarTools 里存着全局 context。
        """
        try:
            from astrbot.core.star.star_tools import StarTools

            return getattr(StarTools, "_context", None)
        except Exception:  # noqa: BLE001 - 老版本没有这个入口
            return None

    def _qq_platform_id(self) -> str:
        """QQ 平台的实例 id。

        AstrBot 主动发消息拿 platform.meta().id 和会话前缀比对，比的是实例 id
        （本机是「大肥鱼」），不是适配器名（aiocqhttp）。写错只会落一条
        「cannot find platform」，插件侧完全无感，所以这里只用 id。
        """
        context = self._astrbot_context()
        if context is None:
            return ""
        try:
            insts = context.platform_manager.get_insts() or []
        except Exception:  # noqa: BLE001 - 拿不到平台列表就别发
            return ""
        for inst in insts:
            try:
                meta = inst.meta()
            except Exception:  # noqa: BLE001 - 老版本只有 metadata 属性
                meta = getattr(inst, "metadata", None)
            name = str(getattr(meta, "name", "") or "")
            if "aiocqhttp" not in name and "qq" not in name.lower():
                continue
            pid = str(getattr(meta, "id", "") or "")
            if not pid:
                pid = str((getattr(inst, "config", None) or {}).get("id") or "")
            if pid:
                return pid
        return ""

    async def _discover_qq_groups(self) -> list:
        """没配群号时自动问一下 QQ 平台有哪些群，最多用前 3 个。"""
        umos = []
        context = self._astrbot_context()
        if context is None:
            return umos
        pid = self._qq_platform_id()
        if not pid:
            logger.info("[douyin_live] 没找到 QQ 平台实例 id，没法自动发现群")
            return umos
        try:
            platforms = context.platform_manager.get_insts() or []
        except Exception:  # noqa: BLE001 - 拿不到平台列表就别发
            return umos
        for platform in platforms:
            try:
                bot = getattr(platform, "bot", None)
                if bot is None:
                    continue
                groups = await bot.api.call_action("get_group_list")
                for item in (groups or [])[:3]:
                    gid = item.get("group_id")
                    if gid:
                        umos.append(f"{pid}:GroupMessage:{gid}")
            except Exception as error:  # noqa: BLE001 - 单个平台失败不影响其它
                logger.info("[douyin_live] 自动发现 QQ 群失败：%s", str(error)[:60])
        if umos:
            logger.info("[douyin_live] 自动发现 QQ 群：%s", umos)
        return umos


    async def _live_notice_loop(self) -> None:
        """盯 data/live_notice.json：控制台点了「启动直播」，就在 QQ 群发开播通知。

        atall=true 才带 @全体；last 落盘到 live_notice_seen.json，
        免得 AstrBot 每次重启把上一条通知再发一遍。
        """
        import os as _os

        path = os.path.join(LIVE_DATA_DIR, "live_notice.json")
        seen_path = os.path.join(LIVE_DATA_DIR, "live_notice_seen.json")
        last = {"at": 0.0}
        try:
            if _os.path.isfile(seen_path):
                with open(seen_path, encoding="utf-8-sig") as handle:
                    last["at"] = float((json.load(handle) or {}).get("at") or 0)
        except Exception as error:  # noqa: BLE001 - 状态文件坏了就当没发过
            logger.warning("[douyin_live] 读开播通知去重文件失败：%s", str(error)[:60])

        def save_seen(value: float) -> None:
            try:
                with open(seen_path, "w", encoding="utf-8") as handle:
                    json.dump({"at": value}, handle)
            except OSError as error:  # noqa: BLE001 - 写不了最多下次重发一次
                logger.warning("[douyin_live] 写开播通知去重文件失败：%s", str(error)[:60])

        attempt = 0
        attempt_stamp = 0.0

        while True:
            await asyncio.sleep(3)
            try:
                if not _os.path.isfile(path):
                    continue
                with open(path, encoding="utf-8-sig") as handle:
                    info = json.load(handle) or {}
                stamp = float(info.get("at") or 0)
                if stamp <= last["at"]:
                    continue
                text = str(info.get("text") or "").strip()
                if not text:
                    continue
                if time.time() - stamp > 300:
                    # 启动时读到的是很久以前的旧文件，别再打扰群里
                    last["at"] = stamp
                    save_seen(stamp)
                    logger.info("[douyin_live] 开播通知已过期（%.0f 秒前），跳过",
                                time.time() - stamp)
                    continue
                umos = self._notice_group_umos(str(info.get("groups") or ""))
                if not umos:
                    umos = await self._discover_qq_groups()
                if not umos:
                    logger.info("[douyin_live] 开播通知（没找到 QQ 群）：%s", text[:40])
                    last["at"] = stamp
                    save_seen(stamp)
                    continue
                context = self._astrbot_context()
                if context is None:
                    # 刚启动时上下文还没就绪：不更新 last，下一轮接着试
                    logger.info("[douyin_live] 开播通知：AstrBot 上下文还没就绪，稍后重试")
                    continue
                atall = bool(info.get("atall", False))
                from astrbot.api.message_components import AtAll, Plain

                chain = MessageChain([AtAll(), Plain(" " + text)] if atall else [Plain(text)])
                if attempt_stamp != stamp:
                    attempt_stamp = stamp
                    attempt = 0
                sent = False
                for umo in umos:
                    try:
                        ok = await context.send_message(umo, chain)
                        if ok:
                            sent = True
                            logger.info("[douyin_live] 开播通知已发%s：%s → %s",
                                        "（@全体）" if atall else "", umo, text[:30])
                        else:
                            logger.warning("[douyin_live] 开播通知没发出去（平台不认这个会话）：%s", umo)
                    except Exception as error:  # noqa: BLE001 - 发不出去别影响直播
                        logger.warning("[douyin_live] 开播通知失败（%s）：%s %s", umo,
                                       type(error).__name__, str(error)[:60])
                if sent:
                    last["at"] = stamp
                    save_seen(stamp)
                else:
                    # 刚启动时 QQ 适配器可能还没连上，隔 3 秒再试，最多 3 次
                    attempt += 1
                    if attempt >= 3:
                        logger.warning("[douyin_live] 开播通知连试 %d 次都没发出去，本次放弃", attempt)
                        last["at"] = stamp
                        save_seen(stamp)
            except Exception as error:  # noqa: BLE001 - 轮询不能挂
                logger.warning("[douyin_live] 开播通知异常：%s", str(error)[:80])

    def _notice_group_umos(self, raw: str) -> list:
        """把「123456,789」这种群号转成 AstrBot 的 umo；已经是 umo 的原样用。"""
        raw = str(raw or "").strip()
        if not raw:
            return []
        import re as _re

        platform = self._qq_platform_id()
        if not platform:
            logger.info("[douyin_live] 没找到 QQ 平台实例 id，通知群号拼不出 umo")
            return []
        umos = []
        # 群号可能用逗号、分号、空格分开（用户实际填的是「623117997;973480978」这种）
        for part in _re.split(r"[,，;；\s]+", raw):
            if part.isdigit():
                umos.append(f"{platform}:GroupMessage:{part}")
            elif "GroupMessage" in part:
                umos.append(part)
        return umos


    def _commit_mic_to_astrbot(self, text: str, nickname: str, channel: str = "mic") -> None:
        """直连没走通时把这句话原样交回 AstrBot。

        注意不能走 `commit_chat()`：它末尾会重新进 `_dispatch()`，channel=mic 时又命中
        「语音直连」分支，变成 直连失败→交回→再直连 的死循环（2026-11-10 实机一次
        刷了十几条同样的日志）。这里直接构造事件提交，绕过那层分派。
        """
        try:
            room = str(self.config.get("room_name") or "douyin_live")
            tag = "#bilibili" if self._current_platform() == "bilibili" else "#douyin"
            # 会话号跟真实通道走：以前写死 #mic，弹幕那条直连失败回退之后
            # 被记进麦克风会话，左栏错位、上下文也串（2026-11-13 复查）。
            base = f"live_room!{room}"
            if channel == "mic" and not base.endswith("#mic"):
                base += "#mic"
            session_id = base + tag
            message = AstrBotMessage()
            message.type = MessageType.GROUP_MESSAGE
            message.group_id = room
            message.sender = MessageMember(user_id=str(nickname or "host"),
                                           nickname=nickname or "主播")
            message.self_id = "douyin_live"
            message.message_str = text
            message.message = [Plain(text=text)]
            message.raw_message = message
            event = DouyinLiveEvent(text, message, self.metadata, session_id, self)
            event.channel = channel
            event.bot = _NullBot()
            self.commit_event(event)
        except Exception as error:  # noqa: BLE001 - 交回失败只能记一笔
            logger.warning("[douyin_live] 交回 AstrBot 失败：%s", str(error)[:80])

    async def _reply_to_mic(self, nickname: str, merged: str, count: int = 1) -> None:
        """把合并后的一段话交给模型，回一句总结或回应。"""
        if not merged:
            return
        if not self._mic_reply_all() and not self._mic_should_reply(merged):
            logger.info("[douyin_live] 这段话没在叫它，不接：%s", merged[:24])
            return
        if self._mic_reply_all():
            # 2026-11-13 用户要求：删掉「不要输出 [不听]…点歌/暂停/调音量」这一长串，
            # 它把「偶尔也点个歌」这类正常回应一起压死了。
            decide = prompt_contract.mic_decide(True)
        else:
            decide = prompt_contract.mic_decide(False)
        if count > 1:
            decide = prompt_contract.mic_merged_note() + decide
        # 总结/合并的回复先看一眼屏幕（只看一次）：主播连着说几句时，画面里往往就是他
        # 正在说的事；不总结的单句不看，免得每次都截图烧视觉额度
        # 只渲染主播这句原话；提示与现场块原样附加在后面。
        # 整段一起渲染会把【弹幕】【屏幕】拆成 [表情 弹幕] 并算进「主播说的」。
        if not self._turn_claim(merged, "mic"):
            return
        self._turn_begin("mic", "mic")
        self._scene_prefetch()
        # 2026-11-13：身份前缀只由下游加一次（以前这里渲染一次、直连又加一次，
        # 变成「[麦克风] 主播：[麦克风] 主播：…」）；现场块由 _dynamic_block 统一提供，
        # 不再拼进这句，避免同一份【弹幕/屏幕/电脑声音】出现两遍。
        merged_note = "（对方连着说了几句，这是合并后的完整意思）" if count > 1 else ""
        text = f"{merged}{merged_note}{decide}"
        text = text[:400]
        if self._speech_backlog():
            self._buffer_pending(nickname, merged, text, "mic")
            logger.info("[douyin_live] 语音排满了，主播这句先攒着：%s", merged[:20])
            return
        # 主播话多时别一条一条回：刚回过一次，这段先攒进缓冲，由 flush_pending
        # 合并成一句总结再回（2026-11-12 用户反馈：回复会堆成山）。
        # 2026-11-11 调整：原来的硬编码 8 秒改成设置项 mic.reply_cooldown（当前 3 秒）；
        # 问句不攒——问一句却先答上一句，「延迟高」的体感有一半来自这里。
        gap_since_reply = time.time() - float(getattr(self, "_last_mic_reply", 0) or 0)
        _per_minute, cooldown = self._mic_limits()
        if gap_since_reply < cooldown and not is_question(merged):
            self._buffer_pending(nickname, merged, text, "mic")
            logger.info("[douyin_live] 麦克风 %.0f 秒内已回过，这段先攒着合并（问句不攒）：%s",
                        cooldown, merged[:24])
            return
        self._reply_ttl = 7000
        logger.info("[douyin_live] 主播说完了：%s", merged[:40])
        self._last_mic_reply = time.time()
        self._mic_reply_times = [t for t in getattr(self, "_mic_reply_times", [])
                                if time.time() - t < 60.0] + [time.time()]
        # 只走一条路：直连开着且没工具意图就直连，别再同时提交给 AstrBot（会回两遍）
        if self._voice_direct_enabled():
            intent_text = self._voice_intent_text(text)
            if not self.VOICE_DIRECT_BLOCK_RE.search(intent_text):
                logger.info("[douyin_live] 语音直连（攒话后）：%s", merged[:30])
                mic_origin = self._mem_origin_for("mic", str(self.config.get("room_name") or "直播间"))
                self._mem_direct["mic"] = mic_origin
                asyncio.create_task(self._memory_note(nickname, merged, "user",
                                                      session=mic_origin))
                asyncio.create_task(self._voice_direct_reply(
                    f"[麦克风] {nickname}：{text}", nickname, "mic"))
                return
        self.commit_chat(nickname, text, str(self.config.get("room_name") or "直播间"), "mic",
                         source=self._current_platform(), context_hint=True)

    def _current_platform(self) -> str:
        """当前直播源是哪个平台，用于给对话流水打标记。"""
        now = time.time()
        if now - float(getattr(self, "_platform_at", 0) or 0) < 15:
            return getattr(self, "_platform_cache", "douyin")
        platform = "douyin"
        try:
            with urllib.request.urlopen("http://127.0.0.1:8897/live/source", timeout=3) as resp:
                mode = str(json.loads(resp.read().decode("utf-8", "ignore")).get("mode") or "douyin")
            platform = "bilibili" if mode == "bilibili" else "douyin"
        except Exception:
            platform = getattr(self, "_platform_cache", "douyin")
        self._platform_cache = platform
        self._platform_at = now
        return platform

    def _log_chat(self, role: str, text: str, channel: str = "live", platform: str = "",
                  activity: str = "") -> None:
        """对话面板读的流水：谁说的、说了什么、哪一路、哪个平台、谁的活动。

        平台要写进每条记录：双平台同时播时对话面板按它分栏，缺字段只能当历史记录放行。
        activity 只服务 UI 的活动判定：观众/主播=user、AI=assistant、系统=system；
        调用方显式给定时优先（提示呈现器会显式写 system）。
        """
        text = str(text or "").strip()
        if not text:
            return                      # 空内容不写，别在悬浮窗里留一行「昵称：」
        # 同一条回复可能被两条路径各写一次（直连带工具 + 语音播放，2026-11-12 悬浮窗反馈），
        # 这里对 AI 回复做 3 秒同文本去重；观众自己的弹幕照常记，不做合并
        now = time.time()
        last = getattr(self, "_log_chat_last", None)
        if role == "大肥鱼" and last and last[0] == text and now - last[1] <= 3.0:
            return
        if role == "大肥鱼":
            self._log_chat_last = (text, now)
        role_text = str(role or "").strip()
        activity_text = str(activity or "").strip().lower()
        if activity_text not in ("user", "assistant", "system"):
            # 旧调用没有 activity：按已知角色补一次，别维护第二套计时状态
            if role_text in ("大肥鱼", "肥鱼"):
                activity_text = "assistant"
            elif role_text in ("系统", "系统通知"):
                activity_text = "system"
            else:
                activity_text = "user"
        platform = str(platform or "").strip().lower()
        if platform not in ("douyin", "bilibili"):
            # 没显式给（欢迎/礼物/语音回复这类）：用最近一次直播源，再没有就按抖音
            platform = str(getattr(self, "_platform_cache", "") or "douyin").lower()
        else:
            self._platform_cache = platform
        try:
            os.makedirs(os.path.dirname(CHAT_LOG), exist_ok=True)
            with open(CHAT_LOG, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"ts": time.time(), "role": role, "channel": channel,
                                         "activity": activity_text,
                                         "platform": platform, "text": text.strip()},
                                        ensure_ascii=False) + "\n")
        except OSError as error:
            logger.warning("[douyin_live] 写对话记录失败：%s", error)

    async def flush_pending(self) -> None:
        """忙完之后，把攒下的弹幕按分数挑着回。"""
        while self._running:
            # 轮询间隔 1.5 → 0.8 → 0.4 秒：语音空出来就尽快补回。
            # 攒着的麦克风句子靠这个轮询捞回来，间隔就是白等的延迟。
            await asyncio.sleep(0.4)
            if not self._pending:
                continue
            # 翻唱期间也不再堵对话；只等语音队列空下来就补回
            if self._speech_backlog():
                continue
            policy = self._traffic_policy(len(getattr(self, "_recent", [])))
            now = time.time()
            ttl = float(policy["ttl"])
            fresh = [it for it in self._pending if now - float(it.get("ts") or 0) <= ttl]
            if len(fresh) != len(self._pending):
                logger.info("[douyin_live] 补回前丢掉超时的 %d 条", len(self._pending) - len(fresh))
                self._pending[:] = fresh
            if not self._pending:
                continue
            size = max(1, int(policy["merge"]))
            batch = sorted(self._pending, key=self._pending_rank, reverse=True)[:size]
            for item in batch:
                self._pending.remove(item)
            if len(batch) == 1:
                item = batch[0]
                nickname, text, channel = item["nickname"], item["text"], item["channel"]
                logger.info("[douyin_live] 补回缓冲消息（分 %d，等了 %.0f 秒）：%s",
                            item["score"], time.time() - item["ts"], text[:24])
            else:
                # 攒了好几条就合成一次总结回复，别一条条念
                parts = []
                for item in batch:
                    tag = "主播" if item["channel"] == "mic" else item["nickname"]
                    parts.append(f"{tag}：{item['text']}")
                nickname = "观众" if any(it["channel"] == "live" for it in batch) else "主播"
                channel = "live" if any(it["channel"] == "live" for it in batch) else "mic"
                text = ("（刚才错过几条）" + "；".join(parts) +
                        "。挑其中一两条简单回应，别逐条复述，也别重复你之前的回答。")
                logger.info("[douyin_live] 补回缓冲消息 %d 条，合并成一次回复", len(batch))
            self._reply_ttl = 7000
            self._mark_replied()
            self.commit_chat(nickname, text[:240], "", channel, batch=len(batch) > 1)
            await asyncio.sleep(MESSAGE_GAP + 0.3)

    def control_playback(self, content: str, nickname: str) -> bool:
        """房管能暂停、继续、切下一首。"""
        if nickname not in MODERATORS:
            return False
        if matcher:
            action, score = matcher.detect_action(content)
            action = action if score >= 80 else None
        else:
            actions = (("下一首", "skip"), ("切歌", "skip"), ("跳过", "skip"),
                       ("暂停", "pause"), ("继续", "resume"), ("接着放", "resume"))
            action = next((a for w, a in actions if w in content), None)
        if action not in ("skip", "pause", "resume"):
            action = None
        if not action:
            return False
        result = {}
        try:
            request = urllib.request.Request(
                f"{self._hub_base()}/{action}", data=b"{}",
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(request, timeout=5) as resp:
                result = json.loads(resp.read().decode("utf-8"))
        except Exception as error:
            logger.warning("[douyin_live] 播放控制失败：%s", error)
        if action == "skip":
            text = "切了下一首" if result.get("ok") else "现在没在放歌"
        elif action == "pause":
            text = "暂停了" if result.get("ok") else "暂停失败，可能没在放"
        else:
            text = "继续放" if result.get("ok") else "继续失败，可能没在放"
        self.write_caption(f"{nickname}：{text}", prio=bubble_policy.BUBBLE_VIEWER, ttl=5000)
        return True

    def _hub_base(self) -> str:
        """从 relay_url 推出中台 HTTP 根地址，避免再写死端口。"""
        return _hub_base_of(self.config)

    def _screen_look_sync(self, reason: str = "主播连着说了几句，回话前看一眼屏幕") -> str:
        """同步看一眼屏幕（给 asyncio.to_thread 用），失败返回空串。

        2026-11-13：第一次补的时候插错了类（落进 DouyinLivePlugin），适配器调用照样
        AttributeError。实现现在放模块级，两个类共用一份。
        """
        return _look_screen_http(self._hub_base(), reason)

    def _shared_context(self, limit: int = 12) -> str:
        """跨平台最近对话（实现在模块级，插件类也用它）。"""
        return _shared_context(limit)

    async def _gift_thanks(self, nickname: str, gift: str, value: int,
                           affinity: dict | None = None) -> None:
        """礼物感谢使用本地模板和事件快照，不读写昵称礼物账。"""
        logger.info("[douyin_live] 礼物感谢触发：%s 送 %s（价值 %s）", nickname, gift, value)
        if not self._live_toggle("gift", True):
            return
        await self._queue_gift_thanks(nickname, gift, int(value), affinity)

    async def _queue_gift_thanks(self, nickname: str, gift: str, value: int,
                                 affinity: dict | None = None) -> None:
        """礼物感谢排队：连击合并，大礼物立刻说。

        2026-11-03：原来 4 秒内的小礼物直接 return，而且「只要在放歌」就整段跳过语音，
        实际效果就是连刷三个礼物只谢一个。现在按人合并 2.5 秒内的连击，一条都不丢；
        放歌也不再挡（靠 /tts/stream 的 duck 把音乐压低）。
        """
        pending = getattr(self, "_gift_pending", None)
        if pending is None:
            pending = self._gift_pending = {}
        stable_key = str(affinity.get("viewer_key") or "") if isinstance(affinity, dict) else ""
        pending_key = stable_key or f"anonymous:{nickname}"
        now = time.time()
        slot = pending.get(pending_key)
        if slot and now - slot["at"] <= 2.5 and value < 50:
            slot["nickname"] = nickname
            slot["count"] += 1
            slot["value"] += value
            slot["at"] = now
            if isinstance(affinity, dict):
                slot["gift_battery"] = affinity.get("gift_battery")
            if gift and gift not in slot["gifts"]:
                slot["gifts"].append(gift)
            return
        slot = {"nickname": nickname, "gifts": [gift], "count": 1, "value": value, "at": now,
                "gift_battery": affinity.get("gift_battery") if isinstance(affinity, dict) else None}
        pending[pending_key] = slot
        logger.info("[douyin_live] 礼物感谢已排队：%s（%s）", nickname, gift)
        if value >= 50:
            await self._flush_gift_thanks(pending_key)
            return
        asyncio.create_task(self._gift_flush_later(pending_key))

    async def _gift_flush_later(self, pending_key: str) -> None:
        await asyncio.sleep(2.6)
        await self._flush_gift_thanks(pending_key)

    async def _flush_gift_thanks(self, pending_key: str) -> None:
        pending = getattr(self, "_gift_pending", {})
        slot = pending.pop(pending_key, None)
        if not slot:
            return
        self._last_gift_thanks = time.time()
        nickname = str(slot.get("nickname") or "这位朋友")
        gifts = [g for g in slot["gifts"] if g and g != "礼物"]
        gift_name = "、".join(dict.fromkeys(gifts)) if gifts else "礼物"
        value = int(slot["value"])
        try:
            total = int(slot.get("gift_battery") or 0)
        except (TypeError, ValueError):
            total = 0
        text = self._gift_text(nickname, gift_name, value, total)
        # 气泡不提前挂：等这句真正开始播再弹（语音和画面同一时刻出现）。
        # 语音没排上（文字模式/队列满）才直接写气泡，不能什么都不显示。
        spoke = False
        if self._gift_voice_enabled():
            spoke = self._speak_stream(text, "live", bubble=True,
                                       bubble_prio=bubble_policy.BUBBLE_GIFT)
        if not spoke:
            self.write_caption(text, prio=bubble_policy.BUBBLE_GIFT,
                               ttl=6000)
            self._log_chat("大肥鱼", text, "live")

    def _is_singing(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self._hub_base()}/state", timeout=2) as resp:
                return json.loads(resp.read().decode("utf-8")).get("current") is not None
        except Exception:
            return False

    def _busy_covering(self) -> bool:
        """翻唱在放的时候不插话；背景歌单（original）在放就照常欢迎。"""
        try:
            with urllib.request.urlopen(f"{self._hub_base()}/state", timeout=2) as resp:
                current = json.loads(resp.read().decode("utf-8")).get("current") or {}
            return bool(current) and str(current.get("mode") or "") != "original"
        except Exception:
            return False

    @staticmethod
    def _local_pick(pool: tuple, key: str, salt: str = "") -> str:
        """按名字挑一句模板；每 10 分钟换一批。

        以前只按名字哈希，同一个人永远挑到同一句，熟客每次进场听到的欢迎一模一样，
        看着就像复读（2026-11-14 用户反馈「太模板化」）。加时间桶后同一人也会换说法，
        同一桶内仍然稳定，不会两分钟里变三次。
        """
        import hashlib
        bucket = int(time.time() // 600)
        raw = f"{key}|{salt}|{bucket}"
        digest = hashlib.md5(raw.encode("utf-8")).hexdigest()
        return pool[int(digest[:8], 16) % len(pool)]

    def _should_welcome(self, nickname: str, window: float = 300.0, uid: str = "",
                        source: str = "douyin", viewer_key: str = "") -> bool:
        """同一个人五分钟内只欢迎一次。

        平台偶尔把同一次进场推两遍（间隔七八秒），原来的 6 秒去重挡不住；
        欢迎语本地按名字拼，两次出来的字一模一样，看着像重复回答。
        """
        now = time.time()
        seen = getattr(self, "_welcome_seen", None)
        if seen is None:
            seen = self._welcome_seen = {}
        uid = str(uid or "").strip()
        key = (str(viewer_key or "").strip()
               or (f"{str(source or 'douyin').strip().lower()}:{uid}" if uid else f"anonymous:{nickname}"))
        last = float(seen.get(key, 0) or 0)
        if now - last < window:
            logger.info("[douyin_live] 刚欢迎过 %s，这次跳过", nickname)
            return False
        seen[key] = now
        if len(seen) > 500:
            seen.clear()
            seen[key] = now
        return True

    def _tts_name(self, nickname: str) -> str:
        """念名字用的版本：去掉表情、符号、下划线，保留汉字、字母、数字。

        2026-11-14 修正：以前只留汉字和数字，把「hw954」念成「954」——气泡和
        语音都变成「954又来啦」，等于把人叫错了（观众本人叫 hw954）。
        现在只剔掉念不出来的东西（emoji、`_`、全角符号），字母和人名一起保留。
        """
        raw = str(nickname or "").strip()
        keep = "".join(ch for ch in raw if ch.isalnum() or "一" <= ch <= "鿿")
        return keep[:12] or "这位朋友"

    def _welcome_text(self, nickname: str, affinity: dict | None = None) -> str:
        """只按事件快照区分真实首次、可信熟客和中性欢迎。"""
        name = self._tts_name(nickname)
        opening = self._local_pick(
            ("哟，{n}", "{n}来啦", "哎，{n}", "{n}到了", "嚯，{n}", "看看谁来了，{n}",
             "{n}冒头了"), name, "open")
        facts = affinity if isinstance(affinity, dict) else {}
        if facts.get("is_first_visit") is True:
            tail = self._local_pick(
                ("第一次见，随便坐", "新面孔啊，坐", "头回来吧，别客气",
                 "眼生，给你留个座", "生面孔，进来暖和暖和"), name, "new")
        else:
            try:
                visits = int(facts.get("visits")) if facts.get("visit_count_known") is True else 0
            except (TypeError, ValueError):
                visits = 0
            if visits >= 2:
                pool = (("又来了啊", "熟人了", "这就算认门了") if visits <= 3 else
                        ("老熟人了", "常客来了", "又碰上你了", "本鱼都熟了"))
                tail = self._local_pick(pool, name, "returning")
            else:
                tail = self._local_pick(
                    ("进来坐", "随便坐", "自己找地儿坐", "先坐会儿", "找个座"), name, "any")
        return (opening.format(n=name) + "，" + tail)[:18]

    def _gift_text(self, nickname: str, gift: str, value: int, total: int) -> str:
        """礼物感谢：按金额分档，本地拼，不走模型。"""
        name = self._tts_name(nickname)
        gift = str(gift or "礼物").strip()[:10]
        if value >= 100:
            head = self._local_pick(("这么大的{g}，{n}", "{n}真舍得，{g}"), name, "big")
        elif value >= 20:
            head = self._local_pick(("{g}收到啦，{n}", "谢啦{n}，{g}"), name, "mid")
        else:
            head = self._local_pick(("{g}谢谢{n}", "{n}的{g}，破费了", "{g}，本鱼记下了"), name, "small")
        text = head.format(g=gift, n=name)
        if total >= GIFT_FULL_WEIGHT:
            text += "，" + self._local_pick(("老朋友了", "都熟客了", "本鱼记着你"), name, "old")
        return text[:26]

    def _follow_text(self, nickname: str) -> str:
        """关注感谢：本地模板，不走模型。"""
        name = self._tts_name(nickname)
        body = self._local_pick(
            ("谢谢{n}关注", "{n}关注了，本鱼记住你", "关注收到，谢啦{n}", "{n}成粉丝了",
             "哟，{n}点关注了", "{n}这就算入伙了", "记下了，{n}是自家人了",
             "{n}按下关注了，得嘞"), name, "follow")
        return body.format(n=name)[:18]

    async def _follow_thanks(self, nickname: str) -> None:
        if not self._live_toggle("follow", True):
            return
        text = self._follow_text(nickname)
        if not text:
            return
        # 气泡跟着语音走：播到这句才弹；语音没走成才直接写气泡
        spoke = False
        if not self._busy_covering() and self._reply_voice_enabled():
            spoke = self._speak_stream(text, "live", bubble=True,
                                       bubble_prio=bubble_policy.BUBBLE_GIFT)
        if not spoke:
            self.write_caption(text, prio=bubble_policy.BUBBLE_GIFT,
                               ttl=6000)
            self._log_chat("大肥鱼", text, "live")

    #: 直播设置里的三个开关 → settings.json 的键（2026-11-12 合并掉 live_toggles.json）
    LIVE_TOGGLE_KEYS = {"welcome": "live.welcome", "gift": "live.gift", "follow": "live.follow"}

    @staticmethod
    def _live_toggle(key: str, default: bool = True) -> bool:
        """控制台「直播设置」里的开关，读中台 settings.json（唯一来源）。"""
        setting_key = DouyinLiveAdapter.LIVE_TOGGLE_KEYS.get(key)
        if not setting_key:
            return default
        return _setting_bool(setting_key, default)

    async def welcome(self, nickname: str, uid: str = "", source: str = "douyin",
                      viewer_key: str = "", event_id: str = "", session_id: str = "",
                      affinity: dict | None = None) -> None:
        """进场欢迎只使用本地模板和事件携带的事实快照。"""
        import time as _time
        now = _time.time()
        # 2026-11-03 优先级：礼物 > 关注 > 进场。欢迎是最高频、最不值钱的寒暄，
        # 节流从 6 秒放宽到 12 秒，并且刚谢过礼物就让路，不能把礼物的语音挤掉。
        if now - getattr(self, "_last_welcome", 0) < 12:
            logger.info("[douyin_live] 欢迎跳过：12 秒节流（上次 %.1fs 前）", now - getattr(self, "_last_welcome", 0))
            return
        if now - getattr(self, "_last_gift_thanks", 0) < 5:
            logger.info("[douyin_live] 欢迎跳过：刚谢过礼物（%.1fs 前）", now - getattr(self, "_last_gift_thanks", 0))
            return
        if self._busy_covering():
            logger.info("[douyin_live] 欢迎跳过：正在放翻唱")
            return
        # 欢迎让路（2026-11-13）：队列里还有要回的弹幕/主播话时，欢迎先别插播。
        # 以前欢迎随时能入队，观众问的话会被「头回来啊，坐」顶掉。
        try:
            backlog = int(self._speech_backlog() or 0)
        except Exception:  # noqa: BLE001 - 读不到就当没积压
            backlog = 0
        if backlog > 0:
            logger.info("[douyin_live] 欢迎让路：队列里还有 %d 条要念", backlog)
            return
        self._last_welcome = now
        if not self._live_toggle("welcome", True):
            logger.info("[douyin_live] 欢迎跳过：开关是关的")
            return
        text = self._welcome_text(nickname, affinity)
        if not text:
            return
        # 气泡跟着语音走：先排语音，播到这句才弹；语音没走成才退回直接写气泡
        spoke = False
        if self._reply_voice_enabled():
            spoke = self._speak_stream(text, "live", bubble=True,
                                       bubble_prio=bubble_policy.BUBBLE_WELCOME)
        if not spoke:
            self.write_caption(text, prio=bubble_policy.BUBBLE_WELCOME,
                               ttl=4000)
            self._log_chat("大肥鱼", text, "live")


    # ---------- 发回去 ----------
    def _write_caption_file(self, text: str, prio: int = 0, ttl: int = 0) -> None:
        """真正落盘写 say.txt（中台不可用时的兜底）。"""
        try:
            path = self.config.get("caption_path") or CAPTION_PATH
            os.makedirs(os.path.dirname(path), exist_ok=True)
            payload = {"text": text, "prio": prio, "ttl": ttl, "source": "reply"}
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError as error:
            logger.warning("[douyin_live] 写气泡失败：%s", error)

    def write_caption(self, text: str, prio: int = 0, ttl: int = 0,
                      merge: bool = True) -> None:
        """写桌宠气泡：观众消息两秒半内合并成一条，不再一条顶一条；主播对话立即显示。"""
        text = str(text or "").strip()
        if not text:
            return
        prio = prio or bubble_policy.BUBBLE_VIEWER
        ttl = ttl or bubble_policy.bubble_ttl(text)
        viewer = bubble_policy.BUBBLE_VIEWER
        # 走中台统一写（中台知道解说的优先级，能判断该不该顶掉）；中台没起就直接写文件
        if merge is False:
            try:
                body = json.dumps({"text": text, "prio": prio, "ttl": ttl,
                                   "source": "reply"}, ensure_ascii=False).encode("utf-8")
                request = urllib.request.Request(
                    f"{self._hub_base()}/bubble/show", data=body,
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(request, timeout=2) as response:
                    if json.loads(response.read().decode("utf-8")).get("ok"):
                        return
            except Exception as error:  # noqa: BLE001 - 中台没起就自己写
                logger.info("[douyin_live] 中台气泡不可用，自己写：%s", str(error)[:40])
            self._write_caption_file(text, prio=prio, ttl=ttl)
            return
        now = time.time()
        buf = getattr(self, "_bubble_buf", None)
        if prio == viewer and merge:
            if buf and now - buf["at"] <= 2.5 and len(buf["text"]) + len(text) <= 56:
                buf["text"] = buf["text"] + "\n" + text
                buf["at"] = now
                buf["ttl"] = max(buf["ttl"], ttl)
                self._arm_bubble_timer()
                return
            self._flush_bubble()
            self._bubble_buf = {"text": text, "prio": prio, "ttl": ttl, "at": now}
            self._arm_bubble_timer()
            return
        self._flush_bubble()
        self._write_bubble_now(text, prio, ttl)

    def _arm_bubble_timer(self) -> None:
        old = getattr(self, "_bubble_timer", None)
        if old is not None:
            try:
                old.cancel()
            except Exception:
                pass
        timer = threading.Timer(2.5, self._flush_bubble)
        timer.daemon = True
        self._bubble_timer = timer
        timer.start()

    def _flush_bubble(self) -> None:
        buf = getattr(self, "_bubble_buf", None)
        if not buf:
            return
        self._bubble_buf = None
        self._write_bubble_now(buf["text"], buf["prio"], buf["ttl"])

    def _write_bubble_now(self, text: str, prio: int, ttl: int) -> None:
        path = str(self.config.get("caption_path") or "")
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"text": text, "prio": prio, "ttl": ttl}, handle, ensure_ascii=False)
        except OSError as error:
            logger.warning("[douyin_live] 写气泡失败：%s", error)

    # ---------- 度量：每轮回复的逐段耗时 ----------
    # ---------- 记忆自检（只读，不改回复） ----------
    def _memory_engine(self):
        """从已加载插件里找 livingmemory 的检索引擎；找不到返回 None。"""
        if not getattr(self, "_mem_probe_done", False):
            self._mem_probe_done = True
            try:
                has_api = hasattr(self.context, "get_all_stars")
            except Exception:  # noqa: BLE001 - 探测不许出错
                has_api = False
            import sys as _sys
            files = [str(getattr(mod, "__file__", "") or "") for mod in list(_sys.modules.values())]
            living = [item for item in files if "livingmemory" in item]
            logger.info("[记忆自检] 探测 get_all_stars=%s 模块=%d 含livingmemory=%d 样例=%s",
                        has_api, len(files), len(living), living[:2])
            try:
                attrs = [name for name in dir(self.context)
                         if "star" in name.lower() or "plugin" in name.lower()]
            except Exception:  # noqa: BLE001 - 探测不许出错
                attrs = []
            logger.info("[记忆自检] context 候选属性：%s", attrs[:15])
        cached = getattr(self, "_mem_engine", None)
        if cached is not None:
            return cached
        # AstrBot v4：插件实例在 astrbot.core.star.star.star_map[模块路径].star_cls
        try:
            from astrbot.core.star import star as _star

            for meta in list(_star.star_map.values()):
                instance = getattr(meta, "star_cls", None)
                initializer = getattr(instance, "initializer", None)
                engine = getattr(initializer, "memory_engine", None) if initializer else None
                if engine is not None and hasattr(engine, "search_memories"):
                    self._mem_engine = engine
                    self._mem_initializer = initializer
                    logger.info("[记忆自检] 通过 star_map 拿到引擎：%s", type(engine).__name__)
                    return engine
        except Exception as error:  # noqa: BLE001 - 拿不到就继续走别的退路
            logger.debug("[记忆自检] star_map 查找失败：%s", str(error)[:80])
        try:
            stars = self.context.get_all_stars()          # AstrBot 插件注册表
        except Exception:  # noqa: BLE001 - 没有这个 API 就当没接
            stars = []
        for star in stars or []:
            initializer = getattr(star, "initializer", None)
            engine = getattr(initializer, "memory_engine", None) if initializer else None
            if engine is not None and hasattr(engine, "search_memories"):
                self._mem_initializer = initializer
                return engine
        # 退路：从已加载模块里找 livingmemory 的全局实例（插件注册表 API 不通用时用）
        import sys as _sys

        for mod in list(_sys.modules.values()):
            path = str(getattr(mod, "__file__", "") or "")
            if "livingmemory" not in path:
                continue
            for value in vars(mod).values():
                initializer = getattr(value, "initializer", None)
                engine = getattr(initializer, "memory_engine", None) if initializer else None
                if engine is not None and hasattr(engine, "search_memories"):
                    self._mem_initializer = initializer
                    return engine
        return None

    # ------------------------------------------------------------ 记忆
    # 2026-11-13 用户要求：别再「一条弹幕存一条记忆」。改成 LM 插件的做法——
    # 原始消息进它的会话库，攒够 N 轮问答后，用它自己的总结流程压成一条记忆。
    MEM_LEGACY_MARK = "在直播间说："

    def _mem_parts(self) -> dict:
        """livingmemory 的 initializer 上挂着引擎/会话管理器/总结处理器/配置。"""
        if not getattr(self, "_mem_initializer", None):
            self._memory_engine()
        init = getattr(self, "_mem_initializer", None)
        if init is None:
            return {}
        return {
            "engine": getattr(init, "memory_engine", None),
            "conversation": getattr(init, "conversation_manager", None),
            "processor": getattr(init, "memory_processor", None),
            "config": getattr(init, "config_manager", None),
        }

    def _mem_mode(self) -> str:
        """summary（默认，攒轮次总结）/ legacy（旧的每条都存）/ off（不写）。"""
        return str(self.config.get("memory_mode") or "summary").strip().lower()

    def _mem_rounds(self, config_manager) -> int:
        """攒多少轮问答总结一次：插件设置优先，否则用记忆插件里的触发轮次。"""
        try:
            own = int(self.config.get("memory_rounds") or 0)
        except (TypeError, ValueError):
            own = 0
        if own > 0:
            return own
        try:
            return int(config_manager.get("reflection_engine.summary_trigger_rounds", 20) or 20)
        except Exception:  # noqa: BLE001 - 读不到就用 20
            return 20

    def _unified_session(self, session_id: str) -> str:
        """拼 AstrBot 真正用的 unified_msg_origin：<平台id>:<消息类型>:<会话号>。

        坑：事件对象构造出来的 unified_msg_origin 用的是 PlatformMetadata.id
        （本插件写的是 douyin_live），而 AstrBot 分发时会按配置里的平台 id
        （本机是「直播间」）重写 session。livingmemory 按后者存和查，
        直接取 event.unified_msg_origin 会写成没人读的作用域（2026-11-14 实测）。
        """
        platform_id = ""
        try:
            import json as _json

            path = os.path.join(os.path.expanduser("~"), "data", "cmd_config.json")
            with open(path, encoding="utf-8-sig") as handle:
                cfg = _json.load(handle)
            for row in (cfg.get("platform") or []):
                if str(row.get("type") or "") == "live_room":
                    platform_id = str(row.get("id") or "")
                    break
        except Exception as error:  # noqa: BLE001 - 读不到就退回 meta.name
            logger.debug("[douyin_live] 读平台 id 失败：%s", str(error)[:60])
        return f"{platform_id or self.metadata.name}:GroupMessage:{session_id}"

    def _mem_origin_for(self, channel: str = "live", room: str = "") -> str:
        """按通道造一个事件，拿到和 commit_chat 同一个 unified 会话号。

        麦克风直连分支不经过 commit_chat，但记忆必须写进主播那条会话；
        手拼 直播间:GroupMessage:... 会和平台名不一致，所以借事件对象算。
        """
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE
        message.group_id = room or str(self.config.get("room_name") or "douyin_live")
        message.sender = MessageMember(
            user_id="host" if channel == "mic" else "viewer",
            nickname="主播" if channel == "mic" else "观众")
        message.self_id = "douyin_live"
        message.message_str = ""
        message.message = [Plain(text="")]
        message.raw_message = message
        base = f"live_room!{message.group_id}"
        tag = "#bilibili" if self._current_platform() == "bilibili" else "#douyin"
        if channel == "mic":
            mic_base = base if base.endswith("#mic") else base + "#mic"
            session_id = mic_base + tag
        else:
            session_id = base + tag
        event = DouyinLiveEvent("", message, self.metadata, session_id, self)
        return self._unified_session(session_id)

    async def _recall_memories(self, query: str, session: str, k: int = 3) -> str:
        """直连路径自己召回几条长期记忆，拼成【记得的事】。

        走 AstrBot 时 livingmemory 会注入；直连绕过了它，所以这里用同一套引擎、
        同一个会话号查，保证两条路看到的是同一份记忆（2026-11-14）。
        """
        if not query or not session:
            return ""
        parts = self._mem_parts()
        engine = parts.get("engine")
        if engine is None:
            return ""
        try:
            rows = await engine.search_memories(query=str(query)[:120], k=k, session_id=session)
        except Exception as error:  # noqa: BLE001 - 召回失败不该挡住回话
            logger.debug("[douyin_live] 直连召回失败：%s", str(error)[:80])
            return ""
        lines = []
        for row in rows or []:
            text = str(getattr(row, "content", "") or "").strip()
            if text:
                lines.append("· " + text[:120])
        if not lines:
            return ""
        logger.info("[douyin_live] 直连召回 %d 条记忆", len(lines))
        return "【记得的事】\n" + "\n".join(lines[:k])

    async def _memory_note(self, nickname: str, text: str, role: str = "user",
                           session: str = "") -> None:
        """把一条消息写进 livingmemory 的会话库（后台，失败不影响回复）。"""
        mode = self._mem_mode()
        if mode == "off":
            return
        parts = self._mem_parts()
        engine, conversation = parts.get("engine"), parts.get("conversation")
        session = str(session or getattr(self, "_mem_session", "") or "")
        if not session:
            return
        try:
            await self._memory_cleanup_legacy()
        except Exception as error:  # noqa: BLE001 - 清理失败不影响写记忆
            logger.debug("[记忆] 旧碎片清理跳过：%s", str(error)[:60])
        if mode == "legacy" or conversation is None:
            # 旧行为：一条一条存。留这个开关，出问题能立刻退回去。
            if engine is None:
                return
            try:
                content = f"{nickname or '观众'} {self.MEM_LEGACY_MARK}{str(text)[:80]}"
                await engine.add_memory(content, session_id=session,
                                        importance=0.4)
                logger.debug("[记忆] 已写入：%s", content[:40])
            except Exception as error:  # noqa: BLE001 - 写入失败不打扰直播
                logger.debug("[记忆] 写入失败：%s", str(error)[:60])
            return
        try:
            await conversation.add_message(
                session_id=session,
                role=role,
                content=str(text or "")[:400],
                sender_name=str(nickname or ("大肥鱼" if role == "assistant" else "观众")),
                platform="douyin",
                is_bot_message=(role == "assistant"),
            )
        except Exception as error:  # noqa: BLE001 - 写会话失败不打扰直播
            logger.warning("[记忆] 会话写入失败：%s", str(error)[:80])
            return
        await self._memory_maybe_summarize(session)

    async def _memory_maybe_summarize(self, session: str) -> None:
        """未总结的对话攒够 N 轮问答，就用 livingmemory 自己的总结流程压成一条记忆。"""
        running = getattr(self, "_mem_summarizing", None)
        if running is None:
            running = self._mem_summarizing = set()
        if session in running:
            return
        running.add(session)
        try:
            parts = self._mem_parts()
            conversation = parts.get("conversation")
            processor = parts.get("processor")
            engine = parts.get("engine")
            config_manager = parts.get("config")
            if not (conversation and processor and engine):
                return
            try:
                total = int(await conversation.store.get_message_count(session))
                done = int(await conversation.get_session_metadata(
                    session, "plugin_summarized_index", 0) or 0)
                rounds = self._mem_rounds(config_manager) if config_manager else 20
                if total - done < rounds * 2:          # 一问一答算一轮
                    return
                messages = await conversation.get_messages_range(session, done, total)
                if not messages:
                    return
                persona_id = ""
                content, metadata, importance = await processor.process_conversation(
                    messages=messages, is_group_chat=True, persona_id=persona_id or None)
                metadata = dict(metadata or {})
                atoms = processor.classify_atoms_from_metadata(
                    metadata=metadata, parent_importance=importance,
                    session_id=session, persona_id=persona_id or None)
                metadata["source_window"] = {
                    "session_id": session, "start_index": done, "end_index": total,
                    "message_count": total - done, "triggered_by": "douyin_live",
                }
                metadata["source_session_id"] = session
                threshold = 0.8
                try:
                    threshold = float(config_manager.get(
                        "reflection_engine.source_retention_importance_threshold", 0.8))
                except Exception:  # noqa: BLE001 - 读不到就用默认阈值
                    pass
                sources = None
                if float(importance) >= threshold:
                    sources = [{"role": str(getattr(item, "role", "")),
                                "content": str(getattr(item, "content", "")),
                                "sender_name": str(getattr(item, "sender_name", "") or ""),
                                "timestamp": getattr(item, "timestamp", 0)} for item in messages]
                await engine.add_memory(
                    content=content, session_id=session, persona_id=persona_id or None,
                    importance=importance, metadata=metadata, atoms=atoms,
                    source_messages=sources)
                await conversation.update_session_metadata(
                    session, "plugin_summarized_index", total)
                logger.info("[记忆] 总结完成：%s 条对话 → 1 条记忆（重要性 %.2f，前 %s 条已压）",
                            total - done, float(importance), total)
            except Exception as error:  # noqa: BLE001 - 失败不推进游标，下次重试
                logger.warning("[记忆] 总结失败（游标不动，下次再试）：%s", str(error)[:120])
        finally:
            running.discard(session)

    async def _memory_cleanup_legacy(self) -> None:
        """一次性删掉旧版本按条写入的碎片记忆（走它的删除接口，索引一起清）。"""
        if getattr(self, "_mem_cleanup_done", False):
            return
        marker = os.path.join(LIVE_DATA_DIR, "memory_cleanup_v1.done")
        if os.path.isfile(marker):
            self._mem_cleanup_done = True
            return
        parts = self._mem_parts()
        engine = parts.get("engine")
        if engine is None:
            return
        self._mem_cleanup_done = True
        try:
            import sqlite3

            db = str(getattr(engine, "db_path", "") or "")
            ids = []
            if db and os.path.isfile(db):
                conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                try:
                    like = "%" + self.MEM_LEGACY_MARK + "%"
                    ids = [row[0] for row in conn.execute(
                        "select id from documents where text like ? and "
                        "cast(json_extract(metadata, '$.importance') as real) <= 0.45",
                        (like,))]
                finally:
                    conn.close()
            removed = 0
            # 走 index_writer 这一层：engine.delete_memory 在适配器上下文里会先按适配器
            # 自己的 id 映射查 get_memory，我们拿 documents.id 去查会查不到，永远返回 False
            # （第一次实测 309 条一条没删掉就是这个原因）。
            remover = getattr(getattr(engine, "index_writer", None), "delete_memory", None)
            if remover is None:
                remover = engine.delete_memory
            for memory_id in ids:
                try:
                    if await remover(int(memory_id)):
                        removed += 1
                except Exception:  # noqa: BLE001 - 单条删不掉就跳过
                    continue
                if removed % 50 == 0:
                    await asyncio.sleep(0.05)
            with open(marker, "w", encoding="utf-8") as handle:
                handle.write(f"{removed}/{len(ids)}")
            logger.info("[记忆] 旧碎片清理完成：%s 条里删掉 %s 条", len(ids), removed)
        except Exception as error:  # noqa: BLE001 - 清理失败下次启动再试
            self._mem_cleanup_done = False
            logger.warning("[记忆] 旧碎片清理失败（下次启动再试）：%s", str(error)[:120])

    def _turn_claim(self, text: str, channel: str) -> bool:
        """向中台申请这条消息的回话权；拿不到就直接放弃这一次回复。"""
        import hashlib as _hashlib

        key = _hashlib.md5(f"{self._current_platform()}|{text}".encode("utf-8")).hexdigest()[:12]
        try:
            data = self._hub_post("/turn/claim",
                                  {"key": key, "text": str(text)[:40], "channel": channel})
        except Exception as error:  # noqa: BLE001 - 中台不可用就照常回，别把直播卡死
            logger.warning("[douyin_live] 申请回话权失败，按通过处理：%s", str(error)[:60])
            return True
        if not data.get("ok", True):
            logger.info("[douyin_live] 这条已经有人回了，跳过：%s", str(text)[:24])
            return False
        return True

    def _turn_begin(self, source: str, channel: str = "live") -> None:
        """一条新消息进来时开始计时；上一轮还没收尾就先把它发出去。"""
        self._turn_finish()
        self._turn = {"source": source, "channel": channel, "t_event": time.time(),
                      "t_first_token": 0.0, "t_first_audio": 0.0, "t_end": 0.0}

    def _turn_mark(self, key: str) -> None:
        turn = getattr(self, "_turn", None)
        if turn and not turn.get(key):
            turn[key] = time.time()

    def _turn_finish(self) -> None:
        turn = getattr(self, "_turn", None)
        if not turn or not turn.get("t_event"):
            return
        self._turn = None
        if not turn.get("t_first_audio"):
            return                      # 没出声音的一轮（文字/失败）不计入时延统计
        turn["t_end"] = turn.get("t_end") or time.time()
        row = {"source": turn["source"], "channel": turn["channel"],
               "t_event": turn["t_event"],
               "token_ms": round((turn.get("t_first_token") or 0) and
                                 (turn["t_first_token"] - turn["t_event"]) * 1000, 1),
               "audio_ms": round((turn["t_first_audio"] - turn["t_event"]) * 1000, 1),
               "prep_ms": round(((turn.get("t_prep") or 0) and
                                 (turn["t_prep"] - turn["t_event"]) * 1000) or 0, 1),
               "conn_ms": round(((turn.get("t_conn") or 0) and
                                 (turn["t_conn"] - turn["t_event"]) * 1000) or 0, 1),
               "total_ms": round((turn["t_end"] - turn["t_event"]) * 1000, 1)}
        try:
            self._hub_post("/turn/trace", row)
        except Exception as error:  # noqa: BLE001 - 度量失败绝不影响回复
            logger.debug("[douyin_live] 上报时延失败：%s", str(error)[:60])

    # ---------- 现场预取：消息一到就先看屏幕，回复不再等 ----------
    def _scene_prefetch(self) -> None:
        """消息到达即后台看一次屏幕（推测执行），生成时读到的就是新描述。

        P2：以前是「回复收尾后按 N 轮补看」，画面永远晚一步；中台 /screen/look
        自带 8 秒缓存与 6 次/分钟限流，重复调用不会额外花钱。
        """
        import threading

        threading.Thread(target=self._scene_prefetch_now, daemon=True).start()

    def _scene_prefetch_now(self) -> None:
        try:
            body = json.dumps({"reason": "消息到达预取"}).encode("utf-8")
            request = urllib.request.Request(
                f"{self._hub_base()}/screen/look", data=body,
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.loads(response.read().decode("utf-8", "ignore"))
            now = time.time()
            if now - float(getattr(self, "_prefetch_logged", 0.0)) > 30.0:
                self._prefetch_logged = now
                logger.info("[douyin_live] 屏幕预取 cached=%s：%s",
                            data.get("cached"), str(data.get("text") or "")[:40])
        except Exception as error:  # noqa: BLE001 - 预取失败不影响说话
            logger.debug("[douyin_live] 屏幕预取失败：%s", str(error)[:60])

    async def send_to_live(self, chain: MessageChain, channel: str | None = None):
        # 通道按三级找：事件上带的（_request_channels）→ 回复队列（_reply_channels）→ 兜底 live。
        # 以前这里是先 `channel = "live"` 再判空，后面两个 if 永远为假，
        # AstrBot 那条回复永远拿不到真实通道，气泡优先级和对话列都会错（2026-11-13 复查）。
        if not channel:
            req_queue = getattr(self, "_request_channels", None)
            if req_queue:
                channel = req_queue.popleft()
                self._request_channels = req_queue
        if not channel:
            queue = getattr(self, "_reply_channels", None)
            if queue:
                now = time.time()
                while queue and now - queue[0][1] > 60:
                    queue.popleft()
                if queue:
                    channel = queue.popleft()[0]
        if not channel:
            channel = "live"

        def _remember(text: str) -> None:
            # 记下直播间这一轮你已经答过什么，主播接话时拿去当上下文
            if channel == "live":
                last = getattr(self, "_last_live", None)
                if last:
                    last["reply"] = text
                    last["at"] = time.time()

        for component in chain.chain:
            if isinstance(component, Record):
                self._play_file(component.file)
                text = LAST_REPLY.get(str(getattr(self, "_session_id", "")), "")
                if not text:
                    text = next(iter(reversed(list(LAST_REPLY.values()))), "")
                if text:
                    # 气泡优先级见 bubble_policy.py：主播 6 > 礼物 5 > 点歌 4 > 观众 3
                    self.write_caption(text, prio=(bubble_policy.BUBBLE_HOST if channel == "mic"
                                                   else bubble_policy.BUBBLE_REQUEST),
                                       ttl=getattr(self, "_reply_ttl", 10000))
                    self._log_chat("大肥鱼", text, channel)
                    _remember(text)
            elif isinstance(component, Plain):
                text = (component.text or "").strip()
                if prompt_contract.SILENT_TOKEN in text or "［不听］" in text:
                    # 模型自己判断这句不该接，静默记一条就完事
                    logger.info("[douyin_live] 模型判断这句不该接，跳过：%s", text[:40])
                    self._skip_count = int(getattr(self, "_skip_count", 0)) + 1
                    # 模型没接这一条：把它从队列里摘掉，别让后面的回复错位到它身上
                    queue = getattr(self, "_reply_channels", None)
                    if queue:
                        queue.popleft()
                    continue
                logger.info("[douyin_live] 回复：%s", text)
                self._last_reply_text = text   # 记账那行要跟这句拼一起显示
                _remember(text)
                # 问答成对：回复也写进会话库，总结时才是完整一轮
                # 只有直连那轮才由插件写助手消息；走全链时 livingmemory 会写
                direct_session = (getattr(self, "_mem_direct", {}) or {}).get(channel, "")
                if direct_session:
                    asyncio.create_task(self._memory_note("大肥鱼", text, "assistant",
                                                          session=direct_session))
                # 气泡跟着声音走：进队列的等真开口时再弹，以前是文字一到就弹，
                # 语音排在后面，观众先看到字、几秒后才听到声。
                if not self._speak_stream(text, channel):
                    self._show_reply_bubble(text, channel)
                    self._log_chat("大肥鱼", text, channel)
        self._turn_mark("t_first_token")
        # 每回一条算一轮：到 N 轮就刷新现场（屏幕 + 电脑声音），N 由设置控制
        # 盯着用量表：AstrBot 一写进来就结算，不猜时间
        self._last_reply_at = time.time()
        # 回复文本在上面已经记好了
        self._wait_usage_and_show()

    def _show_reply_bubble(self, text: str, channel: str = "live", ttl: int = 0,
                           prio: int = 0) -> None:
        text = speech_queue.clean_tool_tags(text)
        if not text:
            return
        if getattr(self, "_turn", None):
            self._turn_mark("t_first_audio")
            import threading as _threading

            _threading.Timer(25.0, self._turn_finish).start()
        # 所有回复都记进「最近说过的话」：语音直连不经过 AstrBot 的回复分支，
        # 以前只有 AstrBot 那条记，直连就一直不知道自己刚说过什么，会揪着同一件事复读。
        recent = getattr(self, "_recent_replies", None)
        if recent is None:
            from collections import deque
            recent = self._recent_replies = deque(maxlen=8)
        if text and (not recent or recent[-1] != text):
            recent.append(text[:40])
        """弹一条回复气泡；语音和文字两条路都用它，样式和时长只这里一份。"""
        try:
            self._hub_post("/context/note", {"kind": "reply", "who": "大肥鱼",
                                             "text": str(text or "")[:160]})
        except Exception:  # noqa: BLE001 - 写不回总线不影响说话
            pass
        # 普通 AI 回复按主播档；欢迎、礼物等本地提示沿用文字模式的优先级。
        prio = prio or bubble_policy.BUBBLE_HOST
        ttl = ttl or bubble_policy.speech_ttl(text)
        # 同一句在 0.4 秒内被写两次（两个调用点）就不重复写
        last = getattr(self, "_bubble_last", None)
        if last and last[0] == text and time.time() - last[1] < 0.4:
            return
        self._bubble_last = (text, time.time())
        logger.info("[douyin_live] 气泡 %s 通道=%s 时长=%.1fs", text[:18], channel, ttl / 1000.0)
        self.write_caption(text, prio=prio, ttl=ttl, merge=False)

    # ---------- 语音场景：直连模型流式生成，按句交给 TTS ----------
    # 带这些意图就交回 AstrBot（只有它能调工具）：点歌、播放控制、查询、管理动作
    VOICE_DIRECT_BLOCK_RE = re.compile(
        r"(点歌|点一首|点首|切歌|下一首|上一首|暂停|继续播|播放|放一?首|唱一?首|来一?首|"
        r"搜一下|搜搜|查一下|查查|收藏|音量|静音|禁言|房管|欢迎|设置|抽奖|礼物|上舰|续费|"
        # 看屏幕交给 AstrBot：那边是正规工具调用，直连没有工具，写了只会念标签
        r"看屏幕|看看屏幕|看下屏幕|看一眼屏幕|屏幕识别|看看屏幕|帮我看眼|看眼屏幕)")






    def _drop_reply_channel(self) -> None:
        """走直连不经过 AstrBot，要把刚压的那条回复渠道弹掉，否则下一条会认错渠道。"""
        try:
            if getattr(self, "_reply_channels", None):
                self._reply_channels.pop()
        except Exception:
            pass

    @staticmethod
    def _voice_intent_text(text: str) -> str:
        """取「主播真正说的那句」用来判工具意图。

        mic 那条路会把原话包成「（昵称刚说）原话（上下文提示）（这是语音聊天，不要点歌…）」，
        包装里就写着「点歌/暂停/切歌/音量」这些词，直接拿去匹配正则的话每句话都会被当工具意图。
        这里把所有中文字括号段整段去掉，剩下的才是原话。
        """
        raw = re.sub(r"（[^（）]*）", "", str(text or ""))
        return raw.strip() or str(text or "").strip()

    def _voice_setting(self, key: str, default):
        """直连相关的开关统一读设置注册表（data/settings.json），和状态栏同一份。"""
        try:
            from lib import settings
            return settings.get(key)
        except Exception:
            return default

    def _danmaku_direct_enabled(self) -> bool:
        """弹幕回复是否走直连（低延迟）；关掉就回 AstrBot 全链路。"""
        return bool(self._voice_setting("danmaku.direct", True))


    def _voice_tools_enabled(self) -> bool:
        return bool(self._voice_setting("voice.direct_tools", True))

    def _voice_web_enabled(self) -> bool:
        return bool(self._voice_setting("voice.direct_web", True))

    def _voice_context_lines(self) -> int:
        try:
            if bool(self._voice_setting("chat.auto_frequency", False)):
                from lib import reply_performance

                value = reply_performance.effective()["context"].get("voice.direct_context", 20)
            else:
                value = self._voice_setting("voice.direct_context", 20)
            return max(1, min(80, int(value)))
        except Exception:
            return 20

    def _voice_system_prompt(self, extra: str = "", with_tools: bool = False) -> str:
        """系统提示词只放**稳定**内容：人设 + 说话方式 + 工具用法。

        `with_tools` 必须和请求里是否真的带 tools 一致：普通直连不带工具，
        就不能在提示里承诺「先调用 look_screen」——模型没有工具可调，只能
        把调用写成 <tool_call> 文本，然后被当成正文念出来（2026-11-11 根因）。


        每轮会变的现场（最近对话、别的平台、屏幕）走 _dynamic_block()，作为单独一条
        用户消息跟在后面。AstrBot 官方文档明确说过：动态内容拼进 system_prompt 会
        破坏模型服务端的提示词缓存，成本约增 7-20 倍，首 token 延迟也明显变高。
        """
        prompt = (self._persona_text() + "\n" +
                  "你在直播间里接主播的话。用口语短句，一句二十到四十个字，"
                  "不要列表、不要客套开场、不要解释自己在做什么。"
                  
                  "")
        if extra:
            prompt += "\n" + extra
        if with_tools:
            try:
                if self._voice_tools_enabled() and self._screen_on():
                    prompt += ("\n如果必须看屏幕才判断得了（主播提到屏幕上的东西、让你看屏幕、"
                               "或者你觉得这句听不懂），先调用 look_screen 看一眼，再回。")
            except Exception:  # noqa: BLE001 - 提示拼不上不影响回复
                pass
        return prompt

    def _dynamic_block(self, view: str = "live") -> str:
        """每轮会变的现场信息：作为用户消息的附加块，不进 system（保护提示词缓存）。

        view 必须由调用方按"这一轮在回谁"传进来，不能用实例属性：
        两条回复并发时（弹幕 + 麦克风）会互相覆盖，观众那条会拿到主播视角的摘要，
        弹幕块被标成"背景，别主动回应"，模型就去答麦克风内容（2026-11-13 复查发现）。
        """
        parts = []
        profile = str(self._voice_setting("voice.context_profile", "balanced") or "balanced")
        if bool(self._voice_setting("chat.auto_frequency", False)):
            from lib import reply_performance

            profile = str(reply_performance.effective()["context_profile"])
        # 身份锚点（2026-11-13）：观众口中的「大肥鱼」就是你自己。
        # 之前 persona 只写了「你是直播间里的搭子」，模型看到弹幕里的「大肥鱼」
        # 就当成第三个人，回成「这大肥鱼我熟啊」（截图现场）。
        parts.append("【身份】你就是大肥鱼；观众说「大肥鱼」「鱼鱼」是在叫你。")
        try:
            recent = self._recent_lines(self._voice_context_lines())
            if recent:
                parts.append("【最近的对话，从旧到新】\n" + recent)
        except Exception:  # noqa: BLE001 - 读不到历史就不带
            pass
        try:
            # 2026-11-13：视图要按会话分开。以前固定要 mic 摘要，
            # 观众那条消息里弹幕被标成「背景，主播没提起就别主动回应」，
            # 而这句话正是要回的那条，语义自相矛盾。
            ctx = self._live_ctx("mic" if view == "mic" else "live")
            summary = str((ctx or {}).get("dialog_summary") or "").strip()
            if summary and profile != "minimal":
                parts.append("【刚才聊的】" + summary)
            # 现场三块（弹幕/屏幕/电脑声音）：直连这条路以前完全没带，模型看不到屏幕
            scene = str((ctx or {}).get("summary") or "").strip()
            if scene:
                parts.append(scene)
                # 屏幕/电脑声音块的状态要按真实内容判：中台永远会拼一个【屏幕】块
                # （没数据就是占位「（屏幕识别没开）」），以前只看块名在不在，
                # 日志恒为「有」，排查"屏幕传了没用"时被误导过（2026-11-13 复查）。
                logger.info("[douyin_live] 直连现场：屏幕=%s 电脑声音=%s",
                            _scene_state(scene, "（屏幕识别没开）", "（最近没有新画面）"),
                            _scene_state(scene, "（电脑声音没开）", "（最近没在放东西）"))
        except Exception:  # noqa: BLE001 - 摘要读不到就不带
            pass
        # QQ 全链的跨平台对话仍由 _shared_context 提供，不混进直播直连。
        try:
            memory = str((getattr(self, "_direct_memory", {}) or {}).get(view) or "")
            if memory:
                parts.append(memory)
        except Exception:  # noqa: BLE001 - 记忆块拼不上不影响现场
            pass
        if not parts:
            return ""
        # 只给带标签的块本身，不再套一句「以下是现场信息…」（用户 2026-11-12 要求去掉多余提示）
        return "\n".join(parts)


    def _hub_post(self, path: str, payload: dict) -> dict:
        """往中台写一条结构化记录（例如把「谁回了谁」记进对话总线）。"""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"{self._hub_base()}{path}", data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST")
        with urllib.request.urlopen(request, timeout=6) as response:
            return json.loads(response.read().decode("utf-8", "ignore"))

    def _hub_get(self, path: str, timeout: float = 8.0) -> dict:
        with urllib.request.urlopen(f"{self._hub_base()}{path}", timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", "ignore"))



    def _post_chat(self, base: str, key: str, payload: dict) -> dict:
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            base + "/chat/completions", data=body,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
            method="POST")
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8", "ignore"))











    def _current_volume(self) -> int:
        """说话音量：读 data/voice_volume.json（控制台第二根滑杆）。"""
        try:
            with open(os.path.join(LIVE_DATA_DIR, "voice_volume.json"), "r",
                      encoding="utf-8-sig") as handle:
                value = float(json.load(handle).get("volume", -1))
            if 0 <= value <= 1:
                return int(round(value * 100))
        except Exception:
            pass
        return int(self.config.get("volume", 40))


    def _pet_endpoint(self) -> str:
        """桌宠服务可用且接口版本兼容才用它；否则退回中台语音，并记一次日志。"""
        api = self._pet_api()
        if not api:
            return ""
        try:
            with urllib.request.urlopen(f"{api}/health", timeout=1.5) as response:
                data = json.loads(response.read().decode("utf-8"))
            version = str(data.get("api_version") or "")
            if version == PET_API_VERSION:
                return api
            if not getattr(self, "_pet_warned", False):
                logger.warning("[douyin_live] 桌宠接口版本 %s 和直播要的 %s 不一致，先走中台语音",
                               version or "未知", PET_API_VERSION)
                self._pet_warned = True
        except Exception as error:
            if not getattr(self, "_pet_warned", False):
                logger.warning("[douyin_live] 桌宠服务不可用，先走中台语音：%s", error)
                self._pet_warned = True
        return ""

    def _pet_api(self) -> str:
        """桌宠语音服务地址（pet-voice-chat），配上就走它，不配就走中台。"""
        try:
            with open(SHARE_CONFIG, "r", encoding="utf-8-sig") as handle:
                return str(json.load(handle).get("pet_api") or "").strip().rstrip("/")
        except Exception:
            return ""

    def _hub_voice_gain(self, ttl: float = 10.0) -> float:
        """从中台取语音增益（10 秒缓存）；取不到返回 0，让调用方用本地配置兜底。"""
        cache = getattr(self, "_voice_gain_cache", None)
        now = time.time()
        if cache and now - cache[0] < ttl:
            return cache[1]
        try:
            with urllib.request.urlopen(f"{self._hub_base()}/voice/gain", timeout=1.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            value = float(data.get("gain") or 0.0)
            if value > 0:
                self._voice_gain_cache = (now, value)
                return value
            logger.warning("[douyin_live] 中台语音增益取到 0，先用本地配置")
        except Exception as error:  # noqa: BLE001 - 中台没起就用兜底
            if not getattr(self, "_gain_warned", False):
                self._gain_warned = True
                logger.warning("[douyin_live] 读中台语音增益失败，先用本地配置：%s",
                               str(error)[:80])
        return 0.0

    def _amped(self, chunk: bytes, channel: str = "live") -> bytes:
        """给语音输出加增益。

        GPT-SoVITS 实测 RMS 约 -22 dBFS、峰值 -5 dBFS，比 QQ 语音通话明显轻。
        用 tanh 软限幅压住接近满幅的样本，避免爆音。

        2026-11-05：麦克风回复比弹幕回复听感轻一截（多句短句、每句一个播放进程、
        起播有静音前导），所以按通道分开给：live 用 tts_output_gain（默认 1.22），
        mic 用 tts_output_gain_mic（默认 1.6）。
        """
        is_mic = str(channel or "") == "mic"
        key = "tts_output_gain_mic" if is_mic else "tts_output_gain"
        default = 1.6 if is_mic else 1.22
        # 唯一来源是中台 /voice/gain（和讲解说/主动互动共用）；中台没起才用本地配置兜底
        gain = self._hub_voice_gain()
        if gain <= 0:
            try:
                gain = float(self.config.get(key) or default)
            except Exception:
                gain = default
        # 2026-11-05：麦克风那 1.5 倍已去掉——偏轻的根因是歌曲滑杆串进了语音音量（已按 PID 解耦），
        # 现在四条语音链路同一个倍数，统一由中台 /voice/gain 决定。
        if gain > 1.0 and chunk:
            # 每次换通道/换增益时记一条，方便核对麦克风和弹幕到底谁响
            marker = getattr(self, "_gain_mark", None)
            if marker != (str(channel), round(gain, 2)):
                self._gain_mark = (str(channel), round(gain, 2))
                logger.info("[douyin_live] 增益生效 通道=%s key=%s gain=%.2f", channel, key, gain)
        if gain <= 1.0 or not chunk:
            return chunk
        try:
            import numpy as np
            data = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) * gain
            # 硬截断而不是 tanh：tanh 会把整段一起压回去，放大等于白做
            limit = 32767.0 * 0.98
            data = np.clip(data, -limit, limit)
            return data.astype(np.int16).tobytes()
        except Exception:
            return chunk


    @staticmethod
    def _normalize_path(path: str) -> str:
        """语音组件里可能是 file:///C:/... 这种 URL，转成真实路径再判断文件是否存在。"""
        raw = str(path or "").strip()
        if raw.lower().startswith("file://"):
            try:
                parsed = urllib.parse.urlparse(raw)
                raw = urllib.parse.unquote(parsed.path or "")
            except ValueError:
                return raw
            if os.name == "nt" and len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
                raw = raw[1:]
        return raw

    def _reply_voice_enabled(self) -> bool:
        """控制台“语音回复”开关：开＝所有回复读出来，关＝只弹文字。

        读不到设置就按平台配置的 play_voice 兜底，不让开关把回复搞没。
        """
        return _setting_bool("voice.reply", bool(self.config.get("play_voice", True)))

    @staticmethod
    def _gift_voice_enabled() -> bool:
        """控制台“礼物感谢发语音”开关，读中台 settings.json；读不到按开处理。"""
        return _setting_bool("gift.thanks_voice", True)

    def _play_file(self, path: str):
        path = self._normalize_path(path)
        if not path:
            return
        if not self._reply_voice_enabled():
            logger.info("[douyin_live] 文字模式，跳过语音：%s", os.path.basename(path))
            return
        self._last_voice = time.time()
        logger.info("[douyin_live] 组件: 语音 %s", path)
        if not os.path.isfile(path):
            logger.warning("[douyin_live] 语音文件不存在: %s", path)
            return
        self._stop_play()
        _speech_claim("reply")
        command = [
            _voice_player(self.config.get("ffplay_path", "ffplay")), "-nodisp", "-autoexit",
            "-loglevel", "quiet", "-volume", str(self._current_volume()), path,
        ]
        # 出声权必须在任何退出路径上还回去：Popen 失败以前只记一行日志，
        # holder 会一直挂在 mic 上，之后所有麦克风回复都被"让出"（2026-11-13 复查）。
        try:
            self._play_proc = subprocess.Popen(
                command, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            try:
                from speech_queue import _register_voice_pid as _register
                _register(self._play_proc.pid, True)
            except Exception:  # noqa: BLE001 - 登记失败最多按旧行为
                pass
            self._report_speaking(True)
            proc = self._play_proc
            if proc is not None:
                try:
                    proc.wait(timeout=180)
                except Exception:
                    pass
        except Exception as error:
            logger.warning("[douyin_live] 播放失败：%s", error)
        finally:
            proc = getattr(self, "_play_proc", None)
            if proc is not None:
                try:
                    from speech_queue import _register_voice_pid as _unregister
                    _unregister(proc.pid, False)
                except Exception:  # noqa: BLE001 - 注销失败无影响
                    pass
            self._report_speaking(False)
            _speech_release("reply")

    def _stop_play(self):
        proc, self._play_proc = self._play_proc, None
        if proc and proc.poll() is None:
            try:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception:
                pass

    async def send_by_session(self, session, message_chain):
        session_id = str(getattr(session, "session_id", "") or "")
        channel = "mic" if "#mic" in session_id else "live"
        await self.send_to_live(message_chain, channel)


@register("douyin_live", "HaoNan", "把直播间弹幕接进 AstrBot（抖音 / B站 共用）", "0.12.2")
class DouyinLivePlugin(Star):
    def __init__(self, context: Context):
        super().__init__(context)

    # 弹幕池只在 danmaku.py 的 chat 分支里维护（点名/提问直通、其余攒批、45 秒超时放行）。
    # 2026-11-11：这里原来还有一个 on_llm_request 池子，导致点名/提问被二次拦截、
    # 实测要等 3 分半才回；已删除，只留一个入口。

    @filter.on_llm_request()
    async def _hide_live_tools(self, event, req) -> None:
        """直播工具只在直播间出现：QQ 等其它会话的请求里，直接把直播工具摘掉。

        AstrBot 的工具表是全局注册的（llm_tools.func_list），核心里没有按平台过滤的机制，
        所以只能每次请求前按 event 的平台名裁剪 req.func_tool。不动全局开关，
        也就不会和面板里手动开关工具互相覆盖。
        """
        try:
            platform = str(event.get_platform_name() or "")
        except Exception:
            platform = ""
        if platform in ("douyin_live", "live_room"):
            return
        toolset = getattr(req, "func_tool", None)
        if not toolset:
            return
        removed = []
        for name in LIVE_TOOL_NAMES:
            try:
                if toolset.get_tool(name):
                    toolset.remove_tool(name)
                    removed.append(name)
            except Exception:
                continue
        if removed:
            logger.debug("[douyin_live] 非直播会话（%s），摘掉直播工具：%s", platform or "未知", "、".join(removed))

    @filter.llm_tool(name="query_favor")
    async def query_favor(self, event: AstrMessageEvent, user: str = "") -> str:
        """查某个人在本直播间的熟悉度（好感度）。有人问「我多少分」「他跟我熟不熟」「谁最熟」时调用。
        回答必须带上被查人的昵称；查不到确切的名字时，用近似匹配给出候选，让对方确认是哪一个。

        Args:
            user(string): 要查的昵称，尽量填准；留空表示查当前发消息的这个人
        """
        import urllib.parse as _up
        import urllib.request as _ur
        who = str(user or "").strip() or str(event.get_sender_name() or "").strip()
        if not who:
            return "不知道要查谁，先告诉我昵称。"

        def fetch(url: str) -> dict:
            with _ur.urlopen(url, timeout=3) as response:
                return json.loads(response.read().decode("utf-8", "ignore"))

        # 平台要跟着消息来源走：B站 观众和白名单是分开存的，写死 douyin 会查不到人
        platform = "douyin"
        uid = ""
        try:
            platform = str(event.get_extra("live_source") or "douyin")
            uid = str(event.get_extra("live_uid") or "")
        except Exception:
            pass
        if platform not in ("douyin", "bilibili"):
            platform = "douyin"
        base = "http://127.0.0.1:8897/affinity?platform=%s&" % platform
        try:
            if uid and not str(user or "").strip():
                data = fetch(base + "uid=" + _up.quote(uid))
                who = str((data.get("item") or {}).get("name") or who)
            else:
                data = fetch(base + "user=" + _up.quote(who))
        except Exception as error:
            return "%s 的好感度没查到：%s" % (who, str(error)[:40])
        item = data.get("item") or {}
        if item.get("last"):
            return ("%s：%s，%.1f 分，发过 %d 条弹幕，送过 %d 电池礼物。"
                    % (who, item.get("level") or "陌生", float(item.get("score") or 0),
                       int(item.get("chat") or 0), int(item.get("gift_battery") or 0)))
        # 精确没找到：按拼音/近似再搜一遍，给出候选让人确认
        try:
            found = fetch(base + "q=" + _up.quote(who)).get("matches") or []
        except Exception:
            found = []
        if found:
            listed = "；".join("%s（%s，%s 分）" % (m["name"], m["level"], m["value"]) for m in found[:3])
            return ("没有叫「%s」的档案，可能你想问的是：%s。确认一下是哪一个。") % (who, listed)
        return "%s：还没有记录，算陌生。" % who

    @filter.llm_tool(name="look_screen")
    async def look_screen(self, event: AstrMessageEvent, reason: str = "") -> str:
        """听不懂主播在说什么、需要看电脑屏幕才能理解时调用；会截一张屏幕并返回画面描述。

        Args:
            reason(string): 为什么要看，比如“主播说这个怎么弄，看不懂”
        """
        if event.get_platform_name() not in ("douyin_live", "live_room"):
            return "这里不是直播间，看不了那边的屏幕。"
        # 截屏 + 视觉模型要十几秒；这是 async 函数，直接同步 urlopen 会把
        # AstrBot 的整个事件循环（抖音和 QQ 一起）卡住，所以丢线程里等。
        caption = await asyncio.to_thread(
            _look_screen_http, _hub_base_of(getattr(self, "config", None)),
            reason or "模型要求看屏幕")
        return caption or "没看清屏幕"


    def _live_status_text(self) -> str:
        """拼一段直播间现状：当前歌、排队、最近弹幕。"""
        import json as _json
        import urllib.request as _ur
        try:
            with _ur.urlopen("http://127.0.0.1:8897/state", timeout=5) as resp:
                state = _json.loads(resp.read().decode("utf-8", "ignore"))
        except Exception:
            return ""
        current = state.get("current") or {}
        queue = state.get("queue") or []
        parts = [f"在放：{current.get('song') or '没在放歌'}"]
        if queue:
            parts.append("排队：" + "、".join(str(item.get("song") or "") for item in queue[:5]))
        try:
            with open(os.path.join(LIVE_DATA_DIR, "events.jsonl"), "r", encoding="utf-8") as handle:
                tail = handle.readlines()[-60:]
            chats = [_json.loads(line) for line in tail if '"text"' in line][-5:]
            if chats:
                parts.append("最近弹幕：" + "；".join(
                    f"{c.get('nickname')}：{c.get('text')}" for c in chats))
        except Exception:
            pass
        return "；".join(parts)

    def _persona_prompt(self) -> str:
        """拿人设原文（缓存一次），给下面的兜底用。"""
        cached = getattr(self, "_persona_cache", None)
        if cached is not None:
            return cached
        prompt = ""
        try:
            persona = self.context.persona_manager.get_persona_v3_by_id("蓝色大肥鱼")
            prompt = str((persona or {}).get("prompt") or "")
        except Exception:
            prompt = ""
        self._persona_cache = prompt
        return prompt

    async def _ensure_persona(self, event: AstrMessageEvent, req) -> None:
        """有些会话走不到人设注入那一步，结果它用通用助手口吻长篇大论。

        这里兜一层：只要这次请求的系统提示里没有「大肥鱼」，就把人设补上。
        """
        try:
            persona = self._persona_prompt()
            if not persona:
                return
            current = str(getattr(req, "system_prompt", "") or "")
            if "大肥鱼" in current:
                return
            req.system_prompt = current + "\n\n# Persona Instructions\n\n" + persona + "\n"
            logger.info("[douyin_live] 这次请求没有带上人设，已补上（%s）",
                        event.get_platform_name())
        except Exception as error:
            logger.warning("[douyin_live] 补人设失败：%s", str(error)[:60])

    @filter.on_llm_request()
    async def _inject_live_status(self, event: AstrMessageEvent, req) -> None:
        await self._ensure_persona(event, req)
        # 事件上记着渠道，直接搬到适配器，等回复时按这个写面板
        try:
            channel = getattr(event, "channel", None)
            if channel:
                adapter = globals().get("ADAPTER_REF")
                if adapter is not None:
                    queue = getattr(adapter, "_request_channels", None)
                    if queue is None:
                        from collections import deque as _deque
                        queue = adapter._request_channels = _deque()
                    queue.append(channel)
        except Exception:
            pass
        """QQ 等平台提问时，把直播间现状挂到系统提示里，它就不会说看不到直播间了。"""
        try:
            if event.get_platform_name() in ("douyin_live", "live_room"):
                return
            status = self._live_status_text()
            shared = _shared_context()
            extra = ""
            if status:
                extra += "\n【直播间现状】" + status
            if shared:
                extra += ("\n【最近跨平台对话】下面是另一个平台的对话，知道就行，不要当成当前对话的对象：\n" + shared)
            if extra and hasattr(req, "system_prompt"):
                req.system_prompt = (req.system_prompt or "") + extra
        except Exception:
            pass

    @filter.on_llm_response()
    async def _capture_reply(self, event: AstrMessageEvent, response):
        """记下模型生成的文字，语音回复时用它弹气泡。"""
        try:
            text = str(getattr(response, "completion_text", "") or "").strip()
            if text:
                LAST_REPLY[str(event.unified_msg_origin)] = text
        except Exception:
            pass

    async def terminate(self):
        pass


def _mic_param(key: str, default, cast=float):
    """麦克风节奏参数从设置读，读不到用默认；频率折算统一走 reply_performance。"""
    try:
        from lib import settings

        return cast(settings.get(key))
    except Exception:  # noqa: BLE001 - 读不到就用默认
        return default
