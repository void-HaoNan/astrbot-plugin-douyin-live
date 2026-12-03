"""直播语音直连：主播说话直接问模型、流式回话、带工具（点歌/查歌/游戏状态/联网）。

P7 拆分产物（第 6 步）：13 个方法原来都在 DouyinLiveAdapter 里。
只搬位置，逻辑没动；聊天记录路径、空 bot 桩、事件类都从 plugin_state 取。
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.request

from astrbot.api import logger

from plugin_state import CHAT_LOG, EVENTS_LOG, DouyinLiveEvent, _NullBot

#: 首句最多攒这么多字就先切一刀出声（不看有没有标点）。
#: 依据：TTS 首包跟首句字数成正比，实测 2 字 364ms / 16 字 1173ms；
#: 首句压到 10 字以内，第一块声音能早 0.5 秒左右，后面的句子照常按标点切。
FIRST_CUT_CHARS = 10


class VoiceDirectMixin:
    """语音直连（P7 拆出来的方法组）。"""

    def _voice_direct_enabled(self) -> bool:
        try:
            if str(self.config.get("voice_direct", True)).lower() == "false":
                return False
        except Exception:
            pass
        # 没有可用的 key 就别抢 AstrBot 的活，否则主播说完会没人应
        cache = getattr(self, "_voice_conn_cache", None)
        if cache and time.time() - cache[0] < 60:
            return cache[1]
        try:
            _base, key, _model = self._llm_conn()
        except Exception:
            key = ""
        self._voice_conn_cache = (time.time(), bool(key))
        return bool(key)


    def _llm_conn(self) -> tuple:
        """只从选定的提供商解析 base / key / model，不保留第二套覆盖字段。"""
        try:
            from lib import llm_pick

            chosen = str(self._voice_setting("llm.chat_provider", "") or "")
            own = str(self._voice_setting("voice.direct_provider", "") or "")
            conn = llm_pick.conn(own, "chat") if own else llm_pick.chat_conn(chosen)
            if conn.get("base") and conn.get("key"):
                return conn["base"].rstrip("/"), conn["key"], str(conn.get("model") or "")
        except Exception as error:  # noqa: BLE001 - 读不到就交回 AstrBot
            logger.info("[douyin_live] 读聊天连接失败：%s", str(error)[:60])
        return "", "", ""

    def _persona_text(self) -> str:
        try:
            context = self._astrbot_context()
            manager = getattr(context, "persona_manager", None)
            if manager is None:
                raise RuntimeError("AstrBot persona_manager 未就绪")
            configured = {}
            for star in context.get_all_stars():
                if star.name == "astrbot_plugin_douyin_live":
                    configured = getattr(star, "config", {}) or {}
                    break
            pid = str(configured.get("interaction_persona") or "蓝色大肥鱼")
            persona = manager.get_persona_v3_by_id(pid)
            prompt = str((persona or {}).get("prompt") or "").strip()
            if not prompt:
                raise LookupError(f"找不到人设：{pid}")
            return prompt
        except Exception as error:
            if not getattr(self, "_persona_warned", False):
                logger.warning("[douyin_live] 读 AstrBot 人设失败，使用兜底：%s: %s",
                               type(error).__name__, str(error)[:120])
                self._persona_warned = True
        return "你是直播间里的搭子，说话口语、有脾气。"


    def _recent_lines(self, limit: int = 30) -> str:
        """最近几十条：主播/我/观众的对话 + 礼物，按时间排好给模型当上下文。"""
        import message_chain

        rows = []
        try:
            with open(CHAT_LOG, "rb") as handle:
                handle.seek(0, 2)
                size = handle.tell()
                handle.seek(max(0, size - 200000))
                raw = handle.read().decode("utf-8", "ignore").splitlines()
            for line in raw[-(limit * 3):]:
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                role = str(item.get("role") or "").strip()
                activity = str(item.get("activity") or "").strip().lower()
                channel = str(item.get("channel") or "")
                if (role in ("大肥鱼", "肥鱼", "系统", "系统通知")
                        or activity in ("assistant", "system")):
                    continue
                who = "主播" if channel == "mic" or role == "主播" else role
                stamp = float(item.get("ts") or 0)
                # 2026-11-13：每条最多 100 字（用户接受 100~200 字），不按日期硬切
                short = text if len(text) <= 100 else text[:99] + "…"
                rows.append((stamp, "%s：%s" % (
                    message_chain.sender_label(who, channel, text), short)))
        except Exception:
            pass
        try:
            with open(EVENTS_LOG, "rb") as handle:  # 礼物单独补几条
                handle.seek(0, 2)
                size = handle.tell()
                handle.seek(max(0, size - 200000))
                raw = handle.read().decode("utf-8", "ignore").splitlines()
            gifts = []
            for line in raw[-400:]:
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                if item.get("type") != "gift":
                    continue
                gifts.append((float(item.get("ts") or 0),
                              "礼物：%s 送了 %s×%d" % (item.get("nickname") or "观众",
                                                      item.get("gift") or "礼物",
                                                      int(item.get("count") or 1))))
            rows.extend(gifts[-6:])
        except Exception:
            pass
        rows.sort(key=lambda item: item[0])
        # 最近对话和相关旧话共用当前条数预算。
        recent_n = max(1, int(limit))
        recent = rows[-recent_n:]
        older = rows[:-recent_n]
        query = str(getattr(self, "_pending_query", "") or "")

        def _grams(src: str) -> set:
            clean = "".join(ch for ch in str(src) if ch.strip())
            return {clean[i:i + 2] for i in range(len(clean) - 1)}

        picked = []
        if query and older:
            target = _grams(query)
            scored = [(len(target & _grams(one)), index) for index, (_, one) in enumerate(older)]
            scored = [item for item in scored if item[0] >= 2]
            scored.sort(reverse=True)
            picked = [older[index] for _, index in scored[:3]]
            picked.sort(key=lambda item: item[0])
        rows = (picked + recent)[-recent_n:]
        # 同一话题短时间内被反复提起时，只留最新的一条。
        # 否则主播连着说十句「鱼那事」，上下文里就整屏都是它，模型会把这件旧事
        # 当成此刻最要紧的事一直追着问（2026-11-10 用户反馈）。
        # 这里不写任何行为规矩，只把「重复」从输入里折叠掉。
        folded = []
        index_of = {}
        # 2026-11-13：折叠循环必须遍历合并后的 rows（picked 只是挑出来的旧话，
        # 没挑到就是空列表，原来写 picked 会把整段最近对话吞掉）
        for ts, text in rows:
            head, _, body = text.partition("：")
            body = body.strip()
            # 折叠键必须带说话人：只按话题合会把「我：群密码是xxx」和
            # 「主播：群密码到底说不说」并成一条，自己的回答被追问覆盖掉，
            # 下一轮它就不记得说过了，继续追问（2026-11-10 用户实测）。
            key = (head.strip() or "?") + "|" + body[:3]
            if key and key in index_of:
                folded[index_of[key]] = (ts, text)      # 用最新说法替换旧的
                continue
            if key:
                index_of[key] = len(folded)
            folded.append((ts, text))
        return "\n".join(text for _ts, text in folded)


    @staticmethod
    def _sentence_cut(text: str, allow_comma: bool = False) -> int:
        """找第一个句末标点。allow_comma 只给第一句用：首句越短，TTS 越早开始合成。"""
        marks = "。！？!?…\n" + ("，,；;" if allow_comma else "")
        for index, char in enumerate(text):
            if char in marks:
                return index
        return -1


    @staticmethod
    def _first_cut(text: str) -> int:
        """首句没有标点时，在 FIRST_CUT_CHARS 附近找个不切断英文/数字的位置。

        只在第一句用一次：切出来的第一段要能独立念通，别把「deepseek」切成
        「deep」+「seek」，也别把「3.5」切成「3」+「.5」。
        """
        index = min(FIRST_CUT_CHARS - 1, len(text) - 1)
        while index > 2:
            prev = text[index - 1]
            if prev.isascii() and prev.isalnum():
                index -= 1
                continue
            break
        return index


    def _tool_specs(self) -> list:
        """给模型的工具表；联网搜索看 voice.direct_web，整组看 voice.direct_tools。"""
        specs = [
            {"type": "function", "function": {
                "name": "song_info",
                "description": "查歌：确认某一首歌在不在、原唱是谁、有没有别的版本。",
                "parameters": {"type": "object", "properties": {
                    "query": {"type": "string", "description": "歌名或歌名+歌手"}},
                    "required": ["query"]}}},
            {"type": "function", "function": {
                "name": "game_status",
                "description": "看当前游戏状态：第几天、季节、天气、地点、金币体力。主播问「现在什么情况」时调用。",
                "parameters": {"type": "object", "properties": {}}}},
            {"type": "function", "function": {
                "name": "skip_song",
                "description": "切歌：主播说切歌、下一首、换一首时调用，切到队列里的下一首。",
                "parameters": {"type": "object", "properties": {}}}},
        ]
        if self._voice_web_enabled():
            specs.append({"type": "function", "function": {
                "name": "web_search",
                "description": "联网搜一下：主播问需要查资料的问题（游戏机制、价格、新闻）时调用。",
                "parameters": {"type": "object", "properties": {
                    "query": {"type": "string", "description": "要搜的关键词"}},
                    "required": ["query"]}}})
        if self._screen_on():
            # 屏幕识别开着才给这个工具：模型自己判断「这句得看画面」时调一次
            specs.append({"type": "function", "function": {
                "name": "look_screen",
                "description": "看一眼前屏幕。主播提到屏幕上的东西、让你看屏幕、"
                               "或者你觉得光听这句话判断不了（看不懂他在说什么）时，调一次再回。",
                "parameters": {"type": "object", "properties": {
                    "reason": {"type": "string", "description": "为什么要看屏幕"}}}}})
        return specs


    def _run_tool(self, name: str, args: dict, text: str = "") -> str:
        """执行一个工具，返回给模型看的短句。失败也返回一句话，别抛异常打断这一轮。

        text 是主播这轮的原话：点歌工具要把它一起交给中台网关（/song/request），
        由 lib/song_intent 判断这句到底是不是在点歌，插件自己不判断。
        """
        import urllib.parse as _up
        try:
            if name == "skip_song":
                # 中台的切歌接口是 /skip，不是 /next（以前写成 /next，一直 404，
                # 模型调了工具也切不动）
                request = urllib.request.Request(
                    f"{self._hub_base()}/skip", data=b"{}",
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(request, timeout=8) as response:
                    result = json.loads(response.read().decode("utf-8", "ignore"))
                if result.get("ok"):
                    return "切了，下一首接着放。"
                return "没在放歌，没得切。"
            if name == "song_info":
                query = str(args.get("query") or "").strip()
                return str(self._hub_get(
                    f"/tools/song?q={_up.quote(query)}", 10).get("text") or "没查到。")
            if name == "game_status":
                return str(self._hub_get("/tools/game", 8).get("text") or "现在没在玩能读状态的游戏。")
            if name == "web_search":
                if not self._voice_web_enabled():
                    return "联网搜索是关的，直接说不确定就行。"
                query = str(args.get("query") or "").strip()
                return str(self._hub_get(
                    f"/tools/web?q={_up.quote(query)}", 30).get("text") or "没搜到。")
            if name == "look_screen":
                if not self._screen_on():
                    return "屏幕识别是关的，看不见屏幕。"
                payload = json.dumps({
                    "reason": str(args.get("reason") or "")[:60]}).encode("utf-8")
                request = urllib.request.Request(
                    f"{self._hub_base()}/screen/look", data=payload,
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(request, timeout=25) as response:
                    result = json.loads(response.read().decode("utf-8", "ignore"))
                text = str(result.get("text") or "").strip()
                if not text:
                    return "看了一眼，但没看清屏幕上是什么。"
                logger.info("[douyin_live] 直连工具看了屏幕：%s", text[:60])
                return text[:200]
        except Exception as error:  # noqa: BLE001 - 工具失败也要让这一轮能说下去
            logger.warning("[douyin_live] 直连工具 %s 失败：%s", name, str(error)[:80])
            return f"工具出错了：{str(error)[:40]}"
        return "没有这个工具。"


    def _report_direct_usage(self, usage: dict, model: str) -> None:
        """把这一轮的 token 报给中台记账（直连不经过 AstrBot，不报就漏账）。"""
        if not usage:
            return
        try:
            prompt = int(usage.get("prompt_tokens") or 0)
            hit = int(usage.get("prompt_cache_hit_tokens")
                      or (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            miss = int(usage.get("prompt_cache_miss_tokens") or 0)
            if not miss:
                # 只给了命中数：未命中就是剩下的那部分；两个都没给就全按未命中算
                miss = max(0, prompt - hit) if hit else prompt
            body = json.dumps({
                "source": "direct",
                "source_id": f"{time.time():.6f}-{os.getpid()}",
                "channel": "live", "model": model,
                "tok_in": miss, "tok_cached": hit,
                "tok_out": int(usage.get("completion_tokens") or 0),
                "ts": time.time(),
            }).encode("utf-8")
            request = urllib.request.Request(
                f"{self._hub_base()}/usage/report", data=body,
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=6) as response:
                response.read()
        except Exception as error:  # noqa: BLE001 - 记不上账不能影响说话
            logger.warning("[douyin_live] 直连用量上报失败：%s", str(error)[:80])


    def _llm_warm_loop(self) -> None:
        """每隔 55 秒发一个 1-token 请求，把到模型的 TLS/DNS 保持在热状态。

        实测建连偶发 4.8 秒（首 token p95 5.2 秒、首包 9.6 秒），而 p50 只有 0.8 秒；
        冷连接是 p95 的元凶，预热只花一个 1-token 请求，不碰流式主路径。
        """
        import time as _time

        while True:
            try:
                base, key, model = self._llm_conn()
                if base and key:
                    body = json.dumps({
                        "model": model, "max_tokens": 1, "stream": False,
                        "messages": [{"role": "user", "content": "hi"}],
                    }).encode("utf-8")
                    request = urllib.request.Request(
                        base + "/chat/completions", data=body,
                        headers={"Content-Type": "application/json",
                                 "Authorization": "Bearer " + key}, method="POST")
                    started = _time.time()
                    with urllib.request.urlopen(request, timeout=8) as response:
                        response.read(64)
                    logger.debug("[直连] 预热 %.2f 秒", _time.time() - started)
            except Exception as error:  # noqa: BLE001 - 预热失败不影响回复
                logger.debug("[直连] 预热失败：%s", str(error)[:60])
            _time.sleep(55.0)

    @staticmethod
    def _conn_alive(conn) -> bool:
        """连接是否还能用：对端已关（读到 EOF）就判死，避免白跑一次请求。"""
        import select
        import socket as _socket

        sock = getattr(conn, "sock", None)
        if sock is None:
            return False
        try:
            readable, _, _ = select.select([sock], [], [], 0)
            if not readable:
                return True
            data = sock.recv(1, _socket.MSG_PEEK)
            return bool(data)
        except Exception:  # noqa: BLE001 - 探测失败就当死连接
            return False

    @staticmethod
    def _pool_key(parts):
        """连接池的键：同一线程复用一条连接，不同线程各用各的。

        2026-11-19 实测 68 次：这个池以前按 (scheme, host, port) 全局共用，主播直连
        和弹幕直连同时进行时，两个线程往同一条 HTTPConnection 上写请求，谁先把
        response.fp 关掉，另一边读流就炸 `'NoneType' object has no attribute 'peek'`。
        按线程分键后两条流各走各的连接，不再互相关门。
        """
        import threading as _threading

        return (parts.scheme, parts.hostname or "", parts.port or 0,
                _threading.get_ident())

    def _pooled_open(self, base: str, body: bytes, headers: dict, timeout: float = 30):
        """复用到 base 的连接，返回一个可迭代的响应对象；失败抛异常由调用方兜底。"""
        import http.client
        import urllib.parse as _parse

        parts = _parse.urlparse(base)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
        prefix = (parts.path or "").rstrip("/")
        key = self._pool_key(parts)
        pool = getattr(self, "_pool", None)
        if pool is None:
            pool = self._pool = {}
        if len(pool) > 8:
            # 按线程分键后池子会随线程数增长；只清已经结束的线程，
            # 不能清别的线程正在读的那条（会把人家的流掐断）。
            import threading as _threading

            alive = {item.ident for item in _threading.enumerate()}
            for stale in list(pool):
                if stale[3] not in alive:
                    try:
                        pool.pop(stale).close()
                    except Exception:  # noqa: BLE001 - 关失败无所谓
                        pass
        attempt = 0
        while True:
            conn = pool.get(key)
            if conn is not None and not self._conn_alive(conn):
                try:
                    conn.close()
                except Exception:  # noqa: BLE001 - 关失败无所谓
                    pass
                pool.pop(key, None)
                conn = None
            if conn is None:
                cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
                conn = cls(host, port, timeout=timeout)
                pool[key] = conn
            try:
                conn.request("POST", prefix + "/chat/completions", body=body, headers=headers)
                response = conn.getresponse()
                # 2026-11-15：复用的 keep-alive 连接可能已经半死——getresponse() 能返回，
                # 但 response.fp 是 None，真正读流时会在 http.client 内部抛
                # 'NoneType' object has no attribute 'peek'（实测偶发 3 次，白跑一轮）。
                # 这里判空按「连接失效」处理，交给下面的重试逻辑换新连接。
                if getattr(response, "fp", None) is None:
                    raise OSError("复用的连接已失效（response.fp 为空）")
                return response
            except Exception:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001 - 关连接失败无所谓
                    pass
                pool.pop(key, None)
                attempt += 1
                if attempt >= 2:
                    raise

    def _stream_answer(self, base: str, key: str, model: str, messages: list,
                       channel: str) -> str:
        """流式出话、按句进语音队列，并把 usage 报给记账。返回完整文字。

        连接状态全部进日志：请求地址/模型、首 token 耗时、总耗时、HTTP 状态、
        错误体、空流——出问题能一眼看出断在连不上、鉴权、还是模型没吐字。
        """
        started = time.time()
        if not getattr(self, "_msgs_dumped", False):
            self._msgs_dumped = True
            logger.info("[直连] 实际提交的消息：%s",
                        json.dumps(messages, ensure_ascii=False)[:2000])
        payload = {"model": model, "stream": True, "temperature": 0.8, "max_tokens": 160,
                   "stream_options": {"include_usage": True}, "messages": messages}
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            base + "/chat/completions", data=body,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
            method="POST")
        logger.info("[直连] 请求 %s/chat/completions model=%s 消息=%d 历史=%d",
                    base, model, len(messages), len(messages) - 2)
        buffer, full, usage, served = "", "", {}, model
        first_token_at = 0.0
        try:
            try:
                response = self._pooled_open(
                    base, body, {"Content-Type": "application/json",
                                  "Authorization": "Bearer " + key})
            except Exception as _pool_err:  # noqa: BLE001 - 复用失败退回 urllib
                logger.debug("[直连] 连接复用失败，退回新建：%s", str(_pool_err)[:60])
                response = urllib.request.urlopen(request, timeout=30)
        except Exception as error:  # noqa: BLE001 - 连不上/超时/鉴权失败都要记下来
            logger.warning("[直连] 连接失败 base=%s model=%s：%s（%.2f 秒）",
                           base, model, str(error)[:160], time.time() - started)
            raise
        self._turn_mark("t_conn")
        with response:
            status = getattr(response, "status", 0) or 0
            kind = str(getattr(response, "headers", {}).get("Content-Type") or "")
            logger.info("[直连] 已连接 status=%s type=%s（%.2f 秒）",
                        status, kind[:40], time.time() - started)
            for raw in response:
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                payload_text = line[5:].strip()
                if payload_text == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload_text)
                except Exception:
                    continue
                if chunk.get("model"):
                    served = str(chunk["model"])
                if chunk.get("usage"):
                    usage = chunk["usage"]
                try:
                    delta = chunk["choices"][0]["delta"].get("content") or ""
                except Exception:
                    continue
                if delta and not first_token_at:
                    first_token_at = time.time() - started
                    self._turn_mark("t_first_token")
                    logger.info("[直连] 首 token %.2f 秒", first_token_at)
                buffer += delta
                full += delta
                while True:
                    # 第一句允许在逗号处切：首句短一半，TTS 首包能早几百毫秒
                    cut = self._sentence_cut(buffer, allow_comma=not full)
                    if cut < 0 and not full and len(buffer) >= FIRST_CUT_CHARS:
                        # 首句一直没标点也别干等：TTS 首包跟首句字数成正比
                        # （实测 2 字 364ms / 16 字 1173ms / 29 字 1035ms），
                        # 攒到 FIRST_CUT_CHARS 字就先切一刀出声，剩下的照常按句子切。
                        cut = self._first_cut(buffer)
                    if cut < 0:
                        break
                    sentence = buffer[:cut + 1].strip()
                    buffer = buffer[cut + 1:]
                    if len(sentence) >= 2:
                        self._speak_stream(sentence, channel, bubble=False)
                if len(buffer) >= 40:      # 一口气没标点也别攒太久
                    self._speak_stream(buffer.strip(), channel, bubble=False)
                    buffer = ""
        tail = buffer.strip()
        if tail:
            self._speak_stream(tail, channel, bubble=False)
        self._report_direct_usage(usage, served)
        if not full.strip():
            logger.warning("[直连] 空回复 base=%s model=%s status=%s 总耗时 %.2f 秒",
                           base, model, getattr(response, "status", "?"), time.time() - started)
        else:
            logger.info("[直连] 完成 首token=%s 总耗时 %.2f 秒 字数=%d",
                        f"{first_token_at:.2f}s" if first_token_at else "无",
                        time.time() - started, len(full))
        try:
            if hasattr(response, "read"):
                response.read()      # 排空，连接才能回到池里复用
        except Exception:  # noqa: BLE001 - 排空失败就丢弃这条连接
            pool = getattr(self, "_pool", None)
            if isinstance(pool, dict):
                pool.clear()
        return full.strip()


    def _voice_direct_worker(self, text: str, nickname: str, channel: str) -> bool:
        """直连生成并念出来；返回 False 表示这一轮没走通（没 key / 请求失败 / 没出字）。"""
        base, key, model = self._llm_conn()
        if not key:
            logger.warning("[douyin_live] 直连没 key，这次跳过（base=%s model=%s）", base or "", model or "")
            return False
        if not getattr(self, "_llm_warm_on", False):
            self._llm_warm_on = True
            import threading as _threading

            _threading.Thread(target=self._llm_warm_loop, daemon=True).start()
        messages = [{"role": "system", "content": self._voice_system_prompt()}]
        dynamic = self._dynamic_block("mic" if channel == "mic" else "live")
        if dynamic:
            # 动态现场放 user 里：system 保持稳定，才能命中服务端的提示词缓存
            messages.append({"role": "user", "content": dynamic})
        messages.append({"role": "user", "content": text})
        try:
            import llm_dump

            llm_dump.dump("direct", channel, messages, text,
                          {"model": model, "base": base})
        except Exception:  # noqa: BLE001 - 落盘失败不影响回话
            pass
        full = self._stream_answer(base, key, model, messages, channel)
        if not full:
            logger.warning("[douyin_live] 直连空回复（base=%s model=%s）", base or "", model or "")
            return False
        # 每句话在开播时已经写过对话记录（speech_queue.on_first_audio），这里只补记忆，
        # 再写一次就会出现「同一句出现两遍」（2026-11-05 悬浮窗反馈）
        # 语音路径播到这句时会自己弹气泡 + 写记录（speech_queue.on_first_audio），
        # 这里只在文字模式（不念）时补一次，避免面板里同一句出现两遍
        if not self._reply_voice_enabled():
            self._show_reply_bubble(full, channel)
            self._log_chat("大肥鱼", full, channel)
        self._remember_spoken(full)
        return True


    def _voice_direct_tools_worker(self, text: str, nickname: str, channel: str) -> bool:
        """带工具的一轮：先问模型要不要调工具，调完再流式出话。

        返回 False 表示这一轮没走通（没 key、请求失败、模型没给内容），调用方应回退 AstrBot。
        """
        base, key, model = self._llm_conn()
        if not key:
            return False
        tools = self._tool_specs()
        messages = [{"role": "system", "content": self._voice_system_prompt(
            "需要查歌、看游戏状态、联网的时候调工具，别猜。", with_tools=True)}]
        dynamic = self._dynamic_block("mic" if channel == "mic" else "live")
        if dynamic:
            messages.append({"role": "user", "content": dynamic})
        messages.append({"role": "user", "content": text})
        try:
            first = self._post_chat(base, key, {
                "model": model, "messages": messages, "tools": tools,
                "tool_choice": "auto", "temperature": 0.7, "max_tokens": 220,
                "stream": False})
        except Exception as error:  # noqa: BLE001 - 直连失败就交回 AstrBot
            logger.warning("[douyin_live] 直连带工具请求失败，回退 AstrBot：%s", str(error)[:80])
            return False
        self._report_direct_usage(first.get("usage") or {},
                                  str(first.get("model") or model))
        message = ((first.get("choices") or [{}])[0] or {}).get("message") or {}
        calls = message.get("tool_calls") or []
        answer = ""
        if calls:
            messages.append({"role": "assistant", "content": message.get("content") or "",
                             "tool_calls": calls})
            for call in calls[:2]:
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                raw_args = str(function.get("arguments") or "{}")
                try:
                    args = json.loads(raw_args)
                except Exception:
                    args = {}
                result = self._run_tool(name, args if isinstance(args, dict) else {}, text)
                logger.info("[douyin_live] 直连工具 %s(%s) → %s", name, raw_args[:40], str(result)[:60])
                messages.append({"role": "tool", "tool_call_id": call.get("id") or "",
                                 "content": str(result)[:400]})
            try:
                try:
                    import llm_dump

                    llm_dump.dump("direct_tools", channel, messages, text,
                                  {"model": model, "base": base,
                                   "tools": [t.get("function", {}).get("name") for t in tools]})
                except Exception:  # noqa: BLE001 - 落盘失败不影响回话
                    pass
                answer = self._stream_answer(base, key, model, messages, channel)
            except Exception as error:  # noqa: BLE001 - 第二轮失败至少把工具结果说出来
                logger.warning("[douyin_live] 直连工具后生成失败：%s", str(error)[:80])
                answer = ""
        else:
            answer = str(message.get("content") or "").strip()
            if answer:
                self._speak_text(answer, channel)
        if not answer:
            return False
        # 同上：语音路径已经写过一遍，这里只兜底文字模式
        if not self._reply_voice_enabled():
            self._show_reply_bubble(answer, channel)
            self._log_chat("大肥鱼", answer, channel)
        self._remember_spoken(answer)
        return True


    async def _voice_direct_tools_reply(self, text: str, nickname: str, channel: str,
                                        message=None, session_id: str = "") -> None:
        session = (getattr(self, "_mem_direct", {}) or {}).get(channel, "")
        try:
            self._direct_memory[channel] = await self._recall_memories(text, session)
        except Exception:  # noqa: BLE001 - 召回失败不影响工具这轮
            self._direct_memory[channel] = ""
        try:
            ok = await asyncio.to_thread(self._voice_direct_tools_worker, text, nickname, channel)
        except Exception as error:  # noqa: BLE001 - 直连炸了要交回 AstrBot，别让主播干等
            logger.warning("[douyin_live] 直连带工具异常，交回 AstrBot：%s", str(error)[:80])
            ok = False
        if ok:
            return
        logger.info("[douyin_live] 直连工具这轮没走通，交回 AstrBot：%s", text[:30])
        try:
            # 用原来那条消息建事件，别自己造一条空的：下游要用 message_obj 和会话号
            event = DouyinLiveEvent(getattr(message, "message_str", text) or text, message,
                                    self.metadata, session_id, self)
            event.channel = channel
            event.bot = _NullBot()
            self.commit_event(event)
        except Exception as error:  # noqa: BLE001 - 回退也失败只能记一笔
            logger.warning("[douyin_live] 回退 AstrBot 失败：%s", str(error)[:80])


    async def _voice_direct_reply(self, text: str, nickname: str, channel: str) -> None:
        # 直连绕过了 livingmemory 的提示词注入，先自己召回几条，worker 里读缓存拼进现场。
        session = (getattr(self, "_mem_direct", {}) or {}).get(channel, "")
        try:
            self._direct_memory[channel] = await self._recall_memories(text, session)
        except Exception as error:  # noqa: BLE001 - 召回失败不影响回话
            self._direct_memory[channel] = ""
            logger.debug("[douyin_live] 直连召回异常：%s", str(error)[:60])
        spoke = False
        # 主播正在生成时打个标记：弹幕那边看到就先攒着，别抢同一个模型接口
        self._mic_busy = True
        try:
            spoke = bool(await asyncio.to_thread(
                self._voice_direct_worker, text, nickname, channel))
        except Exception as error:  # noqa: BLE001 - 直连失败要交回 AstrBot，不能静默
            logger.warning("[douyin_live] 直连语音生成失败：%s", str(error)[:80])
        finally:
            self._mic_busy = False
        if spoke:
            return
        # 已经出过声就别再交回 AstrBot：_stream_answer 是边生成边播的，
        # 播了第一句后请求断了，worker 会返回 False；这时候再走一遍 AstrBot，
        # 用户会听到两段答话（问题清单 #7 的"重复处理"，2026-11-13 复查确认）。
        turn = getattr(self, "_turn", None) or {}
        if turn.get("t_first_audio"):
            logger.info("[douyin_live] 直连中途断过但已经出过声，不再交回 AstrBot：%s", text[:30])
            return
        # 直连失败（中台代理 404、没 key、超时、空回复）以前只记一行日志就丢了，
        # 主播会以为「它不理我」；现在交回 AstrBot 走正常回复链路。
        # 注意用 _commit_mic_to_astrbot 而不是 commit_chat：后者会重新分派、再进直连，死循环。
        logger.info("[douyin_live] 直连没走通，交回 AstrBot：%s", text[:30])
        self._commit_mic_to_astrbot(text, nickname, channel)


