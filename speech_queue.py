"""直播语音的队列与播放：合成、预合成、断句、纠错、播放。

P7 拆分产物（第 6 步）：这些方法原来都在 DouyinLiveAdapter 里（那个类 120 个方法）。
只搬位置，逻辑没动；适配器继承 SpeechMixin，方法里 self.* 指向的还是同一个适配器实例。
依赖的模型名/配置路径从 plugin_state 取。
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import wave

from astrbot.api import logger

#: 排队多久就算过期：观众的话要新鲜（12 秒），麦克风的可以等（25 秒）
#: 排队多久就不念了。live 原来 12 秒，实测一天丢 103 条（正常回复生成 1~2 秒，
#: 前面排两三句就超时）——放宽到 20 秒；真过期也不静默丢，改成落一条文字（见 _worker）。
STALE_SECONDS = {"live": 20.0, "mic": 25.0}

HUB = "http://127.0.0.1:8897"

from plugin_state import FIX_MODEL, SHARE_CONFIG


def _voice_player(config_player: str = "") -> str:
    """语音播放器：优先用独立的 ffplay_voice.exe，让 Windows 把它和音乐分开记账。

    音乐走 ffplay.exe、语音走 ffplay_voice.exe，两边「每应用音量」互不继承，
    切歌时语音就不会跟着歌曲音量走（2026-11-10 反馈）。
    """
    try:
        from lib import voice_player

        path = voice_player.voice_ffplay()
        if path:
            return path
    except Exception:  # noqa: BLE001 - 拿不到就退回原来的 ffplay
        pass
    return config_player or "ffplay"


def _split_speech(text: str, first_chars: int = 8) -> list:
    """把一段回复切成「短首句 + 其余句子」。

    首包时长跟首句字数成正比，所以首句优先在标点/逗号处切，控制在 first_chars 字以内；
    切不动就整段返回（绝不硬切词）。
    """
    text = str(text or "").strip()
    if not text:
        return []
    sentences = []
    buffer = ""
    for char in text:
        buffer += char
        if char in "。！？!?；;\n":
            if buffer.strip():
                sentences.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        sentences.append(buffer.strip())
    if not sentences:
        return [text]
    head = sentences[0]
    if len(head) <= first_chars:
        return sentences
    # 只在标点/逗号处切；找不到就保留整句，绝不硬切（硬切会切出「了。」这种碎片）
    cut = 0
    for index, char in enumerate(head[: first_chars * 2]):
        if char in "，,、：:":
            cut = index + 1
            break
    if cut < 4:
        return sentences
    return [head[:cut]] + _split_speech(head[cut:] + text[len(head):], first_chars)


class SpeechMixin:
    """语音合成与播放（P7 拆出来的方法组）。"""

    def _speech_backlog(self) -> bool:
        """语音排到两条以上就先不接新话，免得一句话拖十几秒。"""
        try:
            return self._speech_queue is not None and self._speech_queue.qsize() >= 2
        except Exception:
            return False


    def _voice_busy(self) -> bool:
        """播放线程是不是正在念一句。它忙的时候预合成才有提前量。"""
        proc = getattr(self, "_play_proc", None)
        try:
            return proc is not None and proc.poll() is None
        except Exception:  # noqa: BLE001 - 判不出来就当不忙，交给播放线程现合成
            return False


    def _clean_speech(self, text: str) -> str:
        """把口语里的口头语和重复词收拾一下，别让模型看到“嗯、呃、大肥鱼大肥鱼”。"""
        cleaned = (text or "").strip()
        if not cleaned:
            return cleaned
        filler = r"^(?:嗯+|呃+|啊+|那个|就是|然后)[，,、\s]*"
        while re.match(filler, cleaned):  # 一次只剥一个，连续多个要循环
            cleaned = re.sub(filler, "", cleaned, count=1)
        cleaned = re.sub(r"(?:^|\s)(?:嗯+|呃+|啊+|那个|就是)(?=\s|$)", " ", cleaned)
        cleaned = re.sub(r"[，,、\s]*(?:嗯+|呃+|啊+)[，,、\s]*", "，", cleaned)
        cleaned = re.sub(r"(.{2,4})\1+", r"\1", cleaned)  # 紧挨着的重复词
        return re.sub(r"\s{2,}", " ", cleaned).strip("，,。 、")


    def _fix_speech(self, text: str) -> str:
        """把语音识别的结果整理成人话：加标点、分句、改同音错字和口误。短句直接放过，省一次模型调用。"""
        if len(text) <= 8 and not re.search(r"[0-9A-Za-z]", text):
            return text
        try:
            with open(SHARE_CONFIG, "r", encoding="utf-8-sig") as handle:
                cfg = json.load(handle)
        except Exception:
            return text
        key = str(cfg.get("llm_key") or "")
        if not key:
            return text
        base = str(cfg.get("llm_base") or "https://api.deepseek.com/v1").rstrip("/")
        system = ("你是直播间的语音整理器。主播叫「大肥鱼」，观众在直播间和她聊天。"
                  "把用户这句语音识别结果整理成通顺的口语：补上合适的逗号、问号、句号，"
                  "改正同音错字和口误，保持原意，不要扩写、不要解释、不要加引号。"
                  "只输出整理后的句子。常见词：大肥鱼、本鱼、直播间、点歌、唱一首、观众。")
        user = text
        previous = getattr(self, "_last_mic", "")
        if previous:
            user = f"上一句：{previous}\n这一句：{text}"
        body = {"model": FIX_MODEL, "temperature": 0,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "max_tokens": 120}
        try:
            request = urllib.request.Request(
                base + "/chat/completions", data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
                method="POST")
            with urllib.request.urlopen(request, timeout=6) as response:
                data = json.loads(response.read().decode("utf-8"))
            fixed = (data["choices"][0]["message"].get("content") or "").strip()
        except Exception as error:
            logger.warning("[douyin_live] 语音纠错失败，用原句：%s", error)
            return text
        fixed = fixed.strip("“”\"' ")
        if not fixed or not (0.5 * len(text) <= len(fixed) <= 2.0 * len(text)):
            return text
        if fixed != text:
            logger.info("[douyin_live] 纠错：%s -> %s", text, fixed)
        return fixed


    def _remember_spoken(self, text: str) -> None:
        if not hasattr(self, "_spoken_history"):
            self._spoken_history = []
        self._spoken_history.append((time.time(), text or ""))
        self._spoken_history = self._spoken_history[-8:]


    def _reply_sentence_limit(self) -> int:
        """按当前有效频率限制回复句数，自动调频也走同一入口。"""
        try:
            from lib import reply_performance

            return int(reply_performance.effective()["sentence_limit"])
        except Exception:  # noqa: BLE001 - 读不到就按最省的模式
            return 1


    def _speak_text(self, text: str, channel: str) -> None:
        """把一段完整文字按句子切好交给语音队列；条数受「说话频率」限制。"""
        buffer = (text or "").strip()
        limit = self._reply_sentence_limit()
        spoken = 0
        while buffer and spoken < limit:
            cut = self._sentence_cut(buffer)
            if cut < 0:
                break
            sentence = buffer[:cut + 1].strip()
            buffer = buffer[cut + 1:].lstrip()
            if len(sentence) >= 2:
                self._speak_stream(sentence, channel, bubble=False)
                spoken += 1
        if buffer.strip() and spoken < limit:
            self._speak_stream(buffer.strip(), channel, bubble=False)


    def _speak_stream(self, text: str, channel: str = "live", bubble: bool = True,
                      bubble_prio: int = 0) -> bool:
        text = clean_tool_tags(text)
        if not text:
            return False
        """把回复文字排队，交给后台逐条播；正在说的那句不许被下一条掐断。

        返回 False 表示这句没进语音队列（文字模式或队列满了），调用方要立刻弹气泡。
        """
        text = (text or "").strip()
        if not text:
            return False
        if not self._reply_voice_enabled():
            logger.info("[douyin_live] 文字模式，跳过语音：%s", text[:20])
            return False
        self._remember_spoken(text)
        # 2026-11-13 晚：不再在这里打断正在播的那句。
        # 以前 mic 通道一入队就 _barge_in()，等于「识别到新内容就砍上一句」——
        # 生成+TTS 要 1~4 秒，新句要出声时上一句正念到一半，实测一天砍了 263 次。
        # 现在一律排队，当前这句念完再播（播放本来是单线程串行，不会叠音）。
        # 首句切短：先合成 12 字以内的首句，其余句子边播边合成（首包直接受首句字数影响）
        _parts = _split_speech(text)
        _tail_parts = _parts[1:] if len(_parts) > 1 else []
        if _tail_parts:
            text = _parts[0]
        # 低流量（队列空闲）且整段不长：不切碎，一次念完，气泡也只弹一条。
        # 高流量时保持按句入队，以便第一句更早出声。
        if _tail_parts:
            _joined = text + "".join(_tail_parts)
            if len(_joined) <= 60 and not self._speech_backlog():
                text, _tail_parts = _joined, []
        # 连属哪个渠道、什么时候入队一起排：排队久了就过期，别念十秒前的话
        item = {"text": text, "channel": channel, "bubble": bool(bubble),
                "bubble_prio": int(bubble_prio), "at": time.time()}
        # 主播的话优先：弹幕已经排在队列里时，把主播这句插到最前面。
        # 以前是先进先出，弹幕一多，主播明明刚说完也要排在几条弹幕后面
        # （2026-11-11 用户反馈：弹幕把麦克风回复拖慢了）。
        if channel == "mic" and self._speech_queue is not None:
            parked = []
            while True:
                try:
                    parked_item = self._speech_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._speech_queue.task_done()
                except Exception:
                    pass
                parked.append(parked_item)
            if parked:
                logger.info("[douyin_live] 主播插队：把 %d 条弹幕挪到后面", len(parked))
            self._speech_queue.put_nowait(item)
            for parked_item in parked:
                self._speech_queue.put_nowait(parked_item)
            # 入队就立刻在后台合成，轮到它时直接播，不用再等 TTS。
            # 2026-11-14 夜间：只在播放线程正忙（队列里排着东西 / 正在念上一句）时才预合成。
            # 队列空的时候 worker 会立刻取走这一条去播，预合成跟播放几乎是同一瞬间发出去的
            # 两个请求，9880 单通道，等于同一句合成两遍：实测 48 次播放里 41% 是这种重复，
            # 首包中位 4.57 秒（无并发的那组 3.08 秒），预合成命中率只有 28%。
            if parked or self._voice_busy():
                threading.Thread(target=self._prefetch, args=(text,), daemon=True).start()
            for _part in _tail_parts:
                try:
                    self._speech_queue.put_nowait({"text": _part, "channel": channel,
                                                   "bubble": bool(bubble), "bubble_prio": int(bubble_prio), "at": time.time()})
                except queue.Full:
                    break
            return True
        try:
            self._speech_queue.put_nowait(item)
        except queue.Full:
            # 满了丢最旧的：最新的内容才是观众正等着听的
            try:
                dropped = self._speech_queue.get_nowait()
                self._speech_queue.task_done()
                logger.warning("[douyin_live] 语音积压，丢弃最旧一句：%s",
                               str((dropped or {}).get("text") if isinstance(dropped, dict)
                                   else dropped)[:20])
            except queue.Empty:
                pass
            try:
                self._speech_queue.put_nowait(item)
            except queue.Full:
                logger.warning("[douyin_live] 语音积压，这句只能出字：%s", text[:20])
                return False
        # 2026-11-14：不再在入队时预合成当前这句。
        # 以前这里发一次、播放时又发一次，9880 是单通道串行，两个请求互相排队，
        # 实测首包 2s 变 5s（预合成命中率只有 28.6%，七成是白烧）。
        # 现在只由播放线程给「下一句」预合成（见 _speech_worker）。
        for _part in _tail_parts:
            try:
                self._speech_queue.put_nowait({"text": _part, "channel": channel,
                                               "bubble": bool(bubble), "bubble_prio": int(bubble_prio), "at": time.time()})
            except queue.Full:
                break
        return True


    def _speech_worker(self) -> None:
        """单线程顺序播放，保证一句接一句，不重叠；排队时顺手把下一句提前合成好。"""
        while self._running:
            try:
                item = self._speech_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            if isinstance(item, dict):
                text = str(item.get("text") or "")
                channel = str(item.get("channel") or "live")
                bubble = bool(item.get("bubble", True))
                bubble_prio = int(item.get("bubble_prio") or 0)
            else:  # 兼容旧格式
                text, channel, bubble, bubble_prio = str(item or ""), "live", True, 0
            queued_at = float(item.get("at") or 0.0) if isinstance(item, dict) else 0.0
            waited = time.time() - queued_at if queued_at else 0.0
            if queued_at and waited > STALE_SECONDS.get(channel, 20.0):
                logger.warning("[douyin_live] 这句话排队 %.0f 秒，过期不念：%s",
                               waited, text[:20])
                # 不念但要把字留下：以前这里直接 continue，面板和对话记录里都没有这条，
                # 观众以为"它压根没回"（2026-11-13 复查）。
                try:
                    self._show_reply_bubble(text, channel, prio=bubble_prio)
                    self._log_chat("大肥鱼", text, channel)
                except Exception as error:  # noqa: BLE001 - 落字失败不影响播放
                    logger.debug("[douyin_live] 过期回复落字失败：%s", str(error)[:60])
                self._speech_queue.task_done()
                continue
            try:
                try:
                    upcoming = list(self._speech_queue.queue)
                    if upcoming:
                        head = upcoming[0]
                        ahead = str(head.get("text") or "") if isinstance(head, dict) else str(head)
                        threading.Thread(target=self._prefetch, args=(ahead,),
                                         daemon=True).start()
                except Exception:
                    pass
                self._play_stream_blocking(text, channel, bubble, bubble_prio)
            except Exception as error:
                logger.warning("[douyin_live] 语音播放异常：%s", error)
            finally:
                self._speech_queue.task_done()


    def warm_tts(self) -> None:
        """预热 TTS：冷启动第一次合成要 2.4 秒，热了只要 1.3 秒。

        实测 2026-11-11：同一句连测三次，首包 2.43 / 1.32 / 1.66 秒。
        开播时合一句短的把模型/显存叫醒，第一条真实回复就不用吃这个冷启动。
        """
        def _run() -> None:
            try:
                body = json.dumps({"text": "嗯，开机。"}, ensure_ascii=False).encode("utf-8")
                request = urllib.request.Request(
                    f"{self._hub_base()}/tts/stream", data=body,
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(request, timeout=60) as response:
                    while response.read(8192):
                        pass
                logger.info("[douyin_live] TTS 预热完成")
            except Exception as error:  # noqa: BLE001 - 预热失败不影响回复
                logger.warning("[douyin_live] TTS 预热失败：%s", str(error)[:80])

        try:
            threading.Thread(target=_run, daemon=True).start()
        except Exception:  # noqa: BLE001
            pass


    def _prefetch(self, text: str) -> None:
        """提前把一句合成好放进内存，轮到它时直接播，不用再等 TTS。

        2026-11-14：加「正在合成」去重。以前只查「已经合成好的缓存」，
        同一句的两次预合成（入队一次、播放线程一次）会同时打到单通道的 9880，
        播放那句反而排在后面——实测首包 2s 变 5s。
        """
        condition = getattr(self, "_tts_condition", None)
        if condition is None:
            condition = self._tts_condition = threading.Condition()
        with condition:
            if text in self._tts_cache:
                return
            inflight = getattr(self, "_tts_inflight", None)
            if inflight is None:
                inflight = self._tts_inflight = set()
            if text in inflight:
                logger.info("[douyin_live] 预合成跳过（同一句已在飞）：%s", text[:16])
                return
            inflight.add(text)
        _prefetch_started = time.time()
        try:
            # 2026-11-12：失败重试一次。失败只打 warning 的话，这一句会退回
            # 同步合成，用户听感上就是「这一句特别慢」，日志里还看不出原因。
            body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
            data_bytes = b""
            last_error = None
            for attempt in (1, 2):
                try:
                    request = urllib.request.Request(
                        f"{self._hub_base()}/tts/stream", data=body,
                        headers={"Content-Type": "application/json"}, method="POST")
                    with urllib.request.urlopen(request, timeout=60) as response:
                        data_bytes = response.read()
                    if data_bytes:
                        break
                except Exception as error:  # noqa: BLE001 - 第一次失败再试一次
                    last_error = error
                    if attempt == 1:
                        time.sleep(0.4)
            if not data_bytes:
                # 两次都没拿到音频：说清是哪句、什么错，别假装成功
                logger.warning("[douyin_live] 提前合成失败（已重试一次）：%s ｜%s",
                               text[:16], str(last_error)[:80])
                return
            try:
                self._tts_cache[text] = data_bytes
                # 按总字节限制（32 MB），不按条数：总结一条就 2 MB 多，
                # 只数条数会爆内存（2026-11-11 实测）。
                while (sum(len(data) for data in self._tts_cache.values())
                       > 32 * 1024 * 1024 and len(self._tts_cache) > 1):
                    self._tts_cache.pop(next(iter(self._tts_cache)))
                logger.info("[douyin_live] 已提前合成：%s（缓存 %d 句，用时 %.2f 秒）",
                            text[:16], len(self._tts_cache), time.time() - _prefetch_started)
            except Exception as error:  # noqa: BLE001 - 写缓存失败不影响播放
                logger.warning("[douyin_live] 写缓存失败：%s", error)
        finally:
            with condition:
                inflight.discard(text)
                condition.notify_all()


    def _play_stream_blocking(self, text: str, channel: str = "live", bubble: bool = True,
                              bubble_prio: int = 0) -> None:
        """把一句回复流式播完（阻塞直到这句说完）。气泡等真出第一块声音再弹。"""
        if not self._reply_voice_enabled():
            return
        shown = {"done": False}

        def on_first_audio() -> None:
            # 气泡跟声音同步：流式合成首包要等 1 秒左右，提前弹就又变成「字先到、声后到」。
            if shown["done"]:
                return
            shown["done"] = True
            # 每句都刷新气泡（不再只在第一句弹）：气泡内容 = 正在念的这句。
            # ttl 给到 60 秒：气泡不靠固定时长消失，等这句念完由播放结束清掉。
            self._show_reply_bubble(text, channel, ttl=60000, prio=bubble_prio)
            self._log_chat("大肥鱼", text, channel)

        # 解说正在说话就别抢：抢不到这一句宁可不说，也别两路声音叠在一起。
        # 但字必须留下——以前这里直接 return，气泡和对话记录都挂在 on_first_audio 里，
        # 等于整句回复彻底消失（2026-11-13 一天 31 次）。
        if not _speech_claim(channel):
            logger.info("[douyin_live] 解说正在说话，这句只说字不出声（通道=%s）", channel)
            try:
                self._show_reply_bubble(text, channel, prio=bubble_prio)
                self._log_chat("大肥鱼", text, channel)
            except Exception as error:  # noqa: BLE001 - 落字失败不影响后面播放
                logger.debug("[douyin_live] 让出时落字失败：%s", str(error)[:60])
            return
        self._stop_play()
        command = [
            _voice_player(self.config.get("ffplay_path", "ffplay")), "-nodisp", "-autoexit",
            "-loglevel", "quiet", "-volume", str(self._current_volume()),
            "-f", "s16le", "-ar", "32000", "-ch_layout", "mono", "-i", "pipe:0",
        ]
        try:
            proc = subprocess.Popen(command, stdin=subprocess.PIPE,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as error:
            logger.warning("[douyin_live] 启动流式播放失败：%s", error)
            return
        self._play_proc = proc
        _register_voice_pid(proc.pid, True)
        self._report_speaking(True)
        # 2026-11-12：以前是 pop —— 用过就从缓存删掉，于是同一句话第二次出现
        # （欢迎模板、复读、总结）还要重新合成，白等一遍。改成 get 保留，
        # 内存有 32 MB 上限兜底，不会涨上天。
        condition = getattr(self, "_tts_condition", None)
        if condition is None:
            condition = self._tts_condition = threading.Condition()
        inflight = getattr(self, "_tts_inflight", None)
        if inflight is None:
            inflight = self._tts_inflight = set()
        _wait_started = time.time()
        with condition:
            _waiting_prefetch = text not in self._tts_cache and text in inflight
            while text not in self._tts_cache and text in inflight:
                condition.wait()
            cached = self._tts_cache.get(text)
        if _waiting_prefetch:
            logger.info("[douyin_live] 等预合成 %.2f 秒 → %s 文本=%s",
                        time.time() - _wait_started,
                        "命中" if cached else "预合成失败，改为现合成",
                        text[:16])
        try:
            gain_now = float(self.config.get("tts_output_gain") or 1.22)
        except Exception:  # noqa: BLE001 - 只是日志
            gain_now = 1.22
        try:
            import queue_svc as _q
            music_vol, voice_vol = _q._session_volumes()
            duck_info = f"duck={_q.DUCK.get('on')}:{_q.DUCK.get('factor')}"
        except Exception:  # noqa: BLE001 - 只是诊断
            music_vol = voice_vol = -1
            duck_info = "duck=?"
        logger.info("[douyin_live] 播放通道=%s ffplay音量=%s 增益=%.2f 会话音量=(音乐%.2f/语音%.2f) %s 缓存=%s 文本=%s",
                    channel, self._current_volume(), gain_now, music_vol, voice_vol,
                    duck_info, "是" if cached else "否", text[:14])
        # 出声权必须在任何退出路径上释放：TTS 连不上、进程被抢、pump 抛异常，
        # 以前都会跳过下面三行，holder 一直挂在 viewer/mic 上，之后麦克风回复每句都
        # 「解说正在说话，这句先让出」（2026-11-13 实测 4 分钟 16 句全丢，中台
        # /speech/state 显示 holder=viewer age 108 秒）。改 try/finally 兜住。
        try:
            if cached:
                try:
                    if proc.stdin:
                        on_first_audio()  # 缓存直接灌进去，立刻就有声音
                        proc.stdin.write(self._amped(cached, channel))   # 缓存也要乘增益，否则比现合成的轻 6 dB
                        proc.stdin.close()
                    logger.info("[douyin_live] 用提前合成好的语音：%s", text[:16])
                except Exception as error:
                    logger.warning("[douyin_live] 播放预合成语音失败：%s", error)
            else:
                self._pump_tts(text, proc, on_first_audio)
            on_first_audio()  # 兜底：流失败时至少把气泡和记录补上
            try:
                proc.wait(timeout=180)
            except Exception:
                pass
        except Exception as error:  # noqa: BLE001 - 播不出来也要把出声权还回去
            logger.warning("[douyin_live] 播放中断，收回出声权：%s", str(error)[:80])
        finally:
            _register_voice_pid(proc.pid, False)
            self._report_speaking(False)
            _speech_release(channel)
            # 语音念完，气泡跟着消失：不再挂固定时长，音停字也停
            self._clear_reply_bubble()


    def _clear_reply_bubble(self) -> None:
        """语音播完清空气泡：气泡时长跟播放对齐，不挂固定时长。"""
        try:
            body = json.dumps({"text": "", "prio": 6, "ttl": 1, "source": "reply"},
                              ensure_ascii=False).encode("utf-8")
            request = urllib.request.Request(
                f"{self._hub_base()}/bubble/show", data=body,
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(request, timeout=2).read()
        except Exception:  # noqa: BLE001 - 清气泡失败不影响播放
            pass

    def _report_speaking(self, speaking: bool) -> None:
        """告诉中台「我正在说话」：麦克风听到自己的声音会被丢掉。"""
        try:
            body = json.dumps({"speaking": bool(speaking)}).encode("utf-8")
            request = urllib.request.Request(
                f"{self._hub_base()}/mic/state", data=body,
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(request, timeout=2).read()
        except Exception:
            pass


    def _pump_tts(self, text: str, proc: subprocess.Popen, on_first=None,
                  channel: str = "live") -> None:
        """后台把 PCM 流灌进 ffplay 的 stdin，边下边播；优先走桌宠语音服务。"""
        body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
        pet = self._pet_endpoint()
        url = f"{pet}/say/stream" if pet else f"{self._hub_base()}/tts/stream"
        logger.info("[douyin_live] 现合成端点=%s 文本=%s",
                    "桌宠" if pet else "中台", text[:16])
        request = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        started = time.time()
        first = None
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                while True:
                    chunk = response.read(8192)
                    if not chunk:
                        break
                    if first is None:
                        first = time.time() - started
                        logger.info("[douyin_live] 语音首包 %.2f 秒", first)
                        if on_first is not None:
                            try:
                                on_first()
                            except Exception:
                                pass
                    if proc.stdin is None:
                        break
                    try:
                        proc.stdin.write(self._amped(chunk, channel))
                    except (BrokenPipeError, OSError):
                        break
        except Exception as error:
            logger.warning("[douyin_live] 流式语音中断：%s", error)
        finally:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass



def _voice_kind(channel: str) -> str:
    """这条回复算哪一档：直播弹幕是观众（最高），麦克风是主播对话。"""
    return "viewer" if str(channel or "") == "live" else "mic"


def _register_voice_pid(pid, on: bool = True) -> None:
    """告诉中台「这个 ffplay 是语音」，音量设置就不会把它当音乐。"""
    try:
        body = json.dumps({"pid": int(pid), "on": bool(on)}).encode("utf-8")
        request = urllib.request.Request(
            HUB + "/voice/pid", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(request, timeout=1.5).read()
    except Exception:  # noqa: BLE001 - 登记失败最多回到旧行为
        pass


def _speech_claim(kind: str = "mic") -> bool:
    """向中台申请出声权。失败也照说：宁可叠一句，也不能因为中台没起就不说话。"""
    try:
        body = json.dumps({"kind": _voice_kind(kind)}).encode()
        request = urllib.request.Request(
            HUB + "/speech/claim", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=3) as response:
            data = json.loads(response.read().decode("utf-8", "ignore"))
        return bool(data.get("ok"))
    except Exception:  # noqa: BLE001 - 仲裁不可用不影响说话
        return True


def _speech_release(kind: str = "mic") -> None:
    """说完释放出声权，让解说能接着说话。"""
    try:
        body = json.dumps({"kind": _voice_kind(kind)}).encode()
        request = urllib.request.Request(
            HUB + "/speech/release", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(request, timeout=3).read()
    except Exception:  # noqa: BLE001 - 释放失败最多让解说多等一会儿
        pass


def clean_tool_tags(text: str) -> str:
    """去掉模型误输出的工具标记，别把标签当正文念出来/显示出来。

    2026-11-11 实测：直连把 <tool_call>look_screen 整段当回复播了，气泡里也是这串标签。
    """
    import re as _re
    if not text:
        return ""
    cleaned = _re.sub(r"<tool_call>.*?(?:</tool_call>|$)", "", str(text), flags=_re.S | _re.I)
    cleaned = _re.sub(r"<tool_call>\s*", "", cleaned, flags=_re.I)
    cleaned = _re.sub(r"</?tool[a-z_]*>", "", cleaned, flags=_re.I)
    cleaned = _re.sub(r"<[^<>]{1,40}>", "", cleaned)
    return cleaned.strip()

