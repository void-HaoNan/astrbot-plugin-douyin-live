"""直播弹幕：解析、打分、限流、去重、礼物权重、缓冲。

P7 拆分产物（第 6 步）：14 个方法原来都在 DouyinLiveAdapter 里。
只搬位置，逻辑没动；礼物表和屏蔽词从 plugin_state 取（那是可变状态，必须共享同一份）。
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import time

from collections import deque

from astrbot.api import logger

from plugin_state import (BLOCKED_NAME_WORDS, GIFT_FULL_WEIGHT, MESSAGE_GAP,
                          _as_int, _emote_text)
import notice_presenter

# 算法层和主模块用同一份（插件目录已在 sys.path 里），缺依赖时退回旧判断
try:
    import matcher
except Exception:  # noqa: BLE001 - 没有算法层就退回关键字判断
    matcher = None


class DanmakuMixin:
    """弹幕处理（P7 拆出来的方法组）。"""

    @staticmethod
    def _safe_name(nickname: str) -> str:
        """昵称里带脏字、亲属称呼这类逆天名字，一律换成“一位观众”，不许念出来。"""
        name = (nickname or "").strip()
        if not name:
            return name
        lowered = name.lower().replace(" ", "")
        for word in BLOCKED_NAME_WORDS:
            if word in lowered:
                return "一位观众"
        return name


    @staticmethod
    def _parse_event(payload) -> dict:
        """把推送统一成 {kind, nickname, text/gift/price/count, room}。

        只认中台原生格式：{"nickname","text","ts"} / {"type":"gift",...} / {"type":"enter",...}。
        旧的 relay.py 格式（{"Type":1,"Data":...}）已随 relay.py 一起作废，不再兼容；
        认不出来返回空 dict，由调用方记一条限流 warning，不允许静默丢。
        """
        if not isinstance(payload, dict):
            return {}
        kind = str(payload.get("type") or "chat").strip().lower()
        if not payload.get("type") and "text" not in payload:
            return {}
        nickname = str(payload.get("nickname") or "").strip()
        platform = str(payload.get("source") or "douyin").strip().lower()
        uid = str(payload.get("user_id") or payload.get("uid") or "")
        stable_key = str(payload.get("viewer_key") or "")
        if not stable_key:
            from lib.identity import viewer_key
            stable_key = viewer_key(platform, uid)
        affinity = payload.get("affinity")
        identity = {"source": platform, "event_id": str(payload.get("event_id") or ""),
                    "viewer_key": stable_key,
                    "session_id": str(payload.get("session_id") or ""),
                    "affinity": affinity if isinstance(affinity, dict) else None}
        if kind == "gift":
            price = _as_int(payload.get("unit_value") or payload.get("price"))
            count = max(1, _as_int(payload.get("count"), 1))
            return {"kind": "gift", "nickname": nickname, "user_id": uid,
                    "gift": str(payload.get("gift") or "").strip(),
                    "price": price, "count": count,
                    "total_value": _as_int(payload.get("total_value"), price * count),
                    **identity}
        if kind in ("enter", "follow"):
            return {"kind": kind, "nickname": nickname, "uid": uid, **identity}
        if kind == "mic":
            return {"kind": "mic", "nickname": nickname or "主播",
                    "text": str(payload.get("text") or "").strip(),
                    "event_id": identity["event_id"]}
        if kind == "barge":
            return {"kind": "barge", "event_id": identity["event_id"]}
        if kind == "chat":
            text = str(payload.get("text") or "").strip()
            if not text:
                return {}
            return {"kind": "chat", "nickname": nickname, "user_id": uid,
                    "text": text, "room": str(payload.get("room") or ""), **identity}
        return {}


    def _log_unparsed(self, raw) -> None:
        """认不出的推送要留痕，但限流：前三条全记，之后每 50 条记一次。"""
        self._unparsed += 1
        if self._unparsed <= 3 or self._unparsed % 50 == 0:
            logger.warning("[douyin_live] 无法识别的推送（累计 %s 条）：%s",
                           self._unparsed, str(raw)[:120])


    async def _handle_payload(self, raw: str):
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return
        # 同一条推送偶尔会来两遍（重连/重复订阅），两秒内完全一样就丢掉。
        # 2026-11-14：礼物必须带上「礼物名 + 数量」——礼物事件没有 text 字段，
        # 只用 (type, 昵称, text) 会把同一个人 6 秒内送的不同礼物全当成重复丢掉
        # （实测 4 件礼物只谢了 1 句）。连击已在采集侧合并成一条，这里不需要 6 秒窗口。
        legacy_key = (str(payload.get("type") or ""), str(payload.get("nickname") or ""),
                      str(payload.get("text") or "")[:40],
                      str(payload.get("gift") or ""), str(payload.get("count") or ""))
        event_id = str(payload.get("event_id") or "")
        key = ("event_id", event_id) if event_id else legacy_key
        now = time.time()
        seen = getattr(self, "_payload_seen", None)
        if seen is None:
            seen = self._payload_seen = {}
        window = 6.0 if str(payload.get("type") or "") in ("enter", "follow", "like") else 2.0
        if now - float(seen.get(key, 0) or 0) < window:
            return
        seen[key] = now
        if len(seen) > 200:
            seen.clear()
        if str(payload.get("type") or "") == "notice":
            notice_presenter.present(payload, self)
            return
        event = self._parse_event(payload)
        kind = event.get("kind")
        if not kind:
            self._log_unparsed(raw)
            return
        if event.get("nickname"):
            event["nickname"] = self._safe_name(event["nickname"])

        if kind == "gift":
            nickname, gift = event.get("nickname", ""), event.get("gift", "")
            if nickname and gift:
                await self._gift_thanks(nickname, gift, event.get("total_value", 0),
                                        affinity=event.get("affinity"))
            return

        if kind == "enter":
            nickname = event.get("nickname", "")
            logger.info("[douyin_live] 进场事件: %s", nickname)
            uid = str(event.get("uid") or "")
            affinity = event.get("affinity")
            if not isinstance(affinity, dict):
                affinity = {}
            duplicate = affinity.get("duplicate_event") is True
            rejected = affinity.get("known") is not False and affinity.get("accepted_enter") is False
            if duplicate or rejected:
                return
            if nickname and self._should_welcome(
                    nickname, uid=uid, source=event.get("source") or "douyin",
                    viewer_key=event.get("viewer_key") or ""):
                await self.welcome(
                    nickname, uid, source=event.get("source") or "douyin",
                    viewer_key=event.get("viewer_key") or "",
                    event_id=event.get("event_id") or "",
                    session_id=event.get("session_id") or "",
                    affinity=affinity or None)
            return

        if kind == "follow":
            nickname = event.get("nickname", "")
            logger.info("[douyin_live] 关注事件: %s", nickname)
            if nickname:
                await self._follow_thanks(nickname)
            return

        if kind == "mic":
            nickname = event.get("nickname", "主播")
            content = event.get("text", "")
            if content:
                await self._handle_mic(nickname, content)
            return

        if kind == "barge":
            # 全双工：主播说话不再打断它，只记一条日志
            logger.info("[douyin_live] 检测到主播插话，保持继续说话（全双工）")
            return

        nickname = event.get("nickname", "")
        content = event.get("text", "")
        if not content:
            return
        # 自己号发的消息不参与对话：否则它会把「同名的人」当成另一个观众，
        # 甚至回自己的话。名单在平台配置的 self_names 里（逗号分隔）。
        self_names = [n.strip() for n in str(self.config.get("self_names") or "蓝色大肥鱼,大肥鱼").split(",") if n.strip()]
        if str(nickname).strip() in self_names:
            logger.info("[douyin_live] 这条是账号自己发的，跳过：%s", content[:24])
            return
        try:
            import emoji_map

            content = emoji_map.explain(content)
        except Exception:
            pass
        room = event.get("room") or str(self.config.get("room_name") or "")
        called = matcher.mentions_self(content) if matcher else ("大肥鱼" in content or "肥鱼" in content)
        if not called:
            content = f"大肥鱼 {content}"
        facts = event.get("affinity") if isinstance(event.get("affinity"), dict) else {}
        affinity_level = str(facts.get("level") or "")
        affinity_score = float(facts.get("score") or 0.0)
        affinity_chat = int(facts.get("chat") or 0)
        affinity_gift = int(facts.get("gift_battery") or 0)
        affinity_last = float(facts.get("last") or 0.0)
        # 昵称由 commit_chat 的消息链统一加（[弹幕] 昵称：内容），这里只放正文。
        # 以前这里包了「【直播间】昵称：」，再被消息链渲染一遍就变成
        # 「[弹幕] 昵称：[表情 直播间]昵称：内容」——昵称重复、【直播间】还被当成表情（2026-11-12 截图）。
        # 好感度档案不再拼进正文（2026-11-13）：以前每条弹幕后面都挂着
        # 「累计来过 9 天，进过 13 趟，发过 219 条弹幕，当前算熟悉」，模型拿到就念数字。
        # 现在只把档案作为结构化字段往下传，需要时由调用方决定用不用。
        text = content
        text = text[: int(self.config.get("max_text_len", 120))]

        now = time.time()
        self._recent.append(now)
        self._recent = [t0 for t0 in self._recent if now - t0 <= 60]
        rate = len(self._recent)

        # 所有弹幕都要进对话日志：悬浮窗是「看直播间在说什么」的地方，
        # 不能因为「这条不打算回」就从显示里消失。
        # 以前这行写在 _accept_danmaku 后面，被挑剩下的弹幕一条都不显示，
        # 用户看到的就是「吞弹幕」——其实收到了，只是没记（2026-11-06）。
        self._log_chat(nickname, event.get("text", ""), "live",
                       str(event.get("source") or "douyin"))

        if self.control_playback(event.get("text", ""), nickname):
            return

        logger.info("[douyin_live] chat 分支到达：%s | must_reply=%s", content[:20], self._must_reply(content))
        # 弹幕池：普通弹幕攒成一批回，**点名/提问立即回**。
        # 2026-11-11 实机日志发现：点名/提问跳过了这里，却又撞进 main.py 的
        # on_llm_request 池子，结果「必须回」的弹幕反而要等凑满 5 条（实测等过 3 分半）。
        # 现在只保留这一个池，main.py 那个已删除。
        must_reply = self._must_reply(content)
        is_batch = False
        pool = getattr(self, "_danmaku_pool", None)
        if pool is None:
            pool = self._danmaku_pool = []
        if must_reply:
            if pool:
                is_batch = True
                recent = "；".join(f"{name}：{item}" for _ts, name, item in pool[-4:])
                text = f"（刚才还有几条弹幕：{recent}）{text}"
                logger.info("[douyin_live] 点名/提问直通，顺带池里 %d 条", len(pool))
                pool.clear()
        else:
            is_batch = True
            pool.append((time.time(), nickname, content))
            age = time.time() - pool[0][0]
            if len(pool) > 12:
                del pool[:-12]
            # 凑不满 5 条也别无限等：最旧的一条等了 45 秒就放行（以前会一直卡着）
            if len(pool) < 5 and age < 45:
                logger.info("[douyin_live] 弹幕进池（%d/5，最旧 %.0f 秒），先不回：%s",
                            len(pool), age, content[:20])
                return
            batch = list(pool)
            pool.clear()
            nickname = "观众"
            text = ("（刚才几条弹幕）" +
                    "；".join(f"{name}：{item}" for _ts, name, item in batch) +
                    "。挑其中一两条简单回应一句，四十字以内，别逐条复述。")
            logger.info("[douyin_live] 弹幕池放行 %d 条（最久等了 %.0f 秒）", len(batch), age)

        # 只有「语音真的排满了」才攒着；翻唱期间照常聊，
        # 不然一首歌两分钟里所有对话都被堵住（2026-11-01 用户反馈）。
        if self._speech_backlog():
            self._buffer_pending(nickname, content, text, "live", affinity=event.get("affinity"))
            return

        # 像真人一样挑着回：人少全回，人多按分数和每分钟预算
        if not self._accept_danmaku(nickname, content, rate, affinity=event.get("affinity")):
            return

        ttl = 10000 if rate <= 6 else (7000 if rate <= 15 else 3000)
        if rate > 15:
            text = text + "（直播间人多，简短回答，二十字以内）"

        # 记下这一轮观众说了什么，等主播接话时给模型当上下文
        merged_text = await self._merge_burst(nickname, text)
        if merged_text is None:
            return
        text = merged_text
        self._last_live = {"viewer": event.get("text", ""), "nickname": nickname,
                           "reply": "", "at": time.time()}
        if not hasattr(self, "_recent_live"):
            self._recent_live = deque(maxlen=6)
        self._recent_live.append(f"{nickname}：{event.get('text', '')}")
        self._reply_ttl = ttl
        self._mark_replied()
        base_gap = MESSAGE_GAP if rate <= 6 else 0.8
        # 主播那边正在生成回复：弹幕先攒着，等它说完再补，别两边抢同一个模型接口
        if getattr(self, "_mic_busy", False):
            self._buffer_pending(nickname, content, text, "live", affinity=event.get("affinity"))
            logger.info("[douyin_live] 主播正在回话，弹幕先攒着：%s", content[:24])
            return
        # 主播正在说话就往后让几秒：降优先级，不是不回。判定放在线程里，别卡事件循环。
        await asyncio.sleep(await asyncio.to_thread(self._danmaku_gap, base_gap))
        text = _emote_text(text)
        try:
            event.set_extra("live_source", str(event.get("source") or "douyin"))
            event.set_extra("live_uid", str(event.get("user_id") or ""))
        except Exception:
            pass
        self.commit_chat(nickname, text, room, "live", affinity_level,
                         str(event.get("user_id") or ""), affinity_score,
                         affinity_chat, affinity_gift, affinity_last,
                         str(event.get("source") or "douyin"), batch=is_batch)


    @staticmethod
    def _gift_value(affinity: dict | None = None) -> int:
        """只读当前事件快照，UID 事件绝不回退昵称档案。"""
        if not isinstance(affinity, dict):
            return 0
        try:
            return max(0, int(affinity.get("gift_battery") or 0))
        except (TypeError, ValueError):
            return 0


    def _score_danmaku(self, nickname: str, content: str,
                       affinity: dict | None = None) -> int:
        """给一条弹幕打分：像真人一样，先回叫自己名字的、提问的、常送礼的。"""
        text = (content or "").strip()
        if not text:
            return 0
        score = 20
        if matcher:
            score += sum(matcher.score_text(text).values())
        else:
            if "大肥鱼" in text or "肥鱼" in text:
                score += 25
            if any(word in text for word in ("?", "？", "吗", "怎么", "为什么", "什么", "呢", "干嘛")):
                score += 15
            if any(word in text for word in ("点歌", "唱", "来一首", "来首", "翻唱")):
                score += 20
        if 5 <= len(text) <= 60:
            score += 10
        # 整条只有 [表情] 的，价值很低
        if re.fullmatch(r"(?:\[[^\]]{1,8}\])+", text):
            score -= 30
        elif len(text) <= 2:
            score -= 10
        # 常送礼的观众多回一点
        gift = self._gift_value(affinity)
        if gift > 0:
            score += min(30, gift * 30 // GIFT_FULL_WEIGHT)
        score += random.randint(0, 20)
        return max(0, min(100, score))


    def _traffic_policy(self, rate: int) -> dict:
        """三档回复模式。rate 是最近一分钟的弹幕量。

        low  ≤6/分：全回，缓冲最多 20 条，一次最多合并 3 条，40 秒还没回就丢；保底回 6 条。
        mid  ≤25/分：分数门槛 6→30 递增，每分钟最多 12 条，缓冲 10 条，合并 2 条，30 秒过期。
        high >25/分：门槛 40，每分钟最多 8 条（设置更低时按设置），缓冲 6 条，不合并，12 秒过期。

        2026-11-05 用户要求「多与观众互动」：三档的条数和门槛都放宽了一档，
        观众互动的优先级另由 speech_arbiter 保证（观众 > 麦克风 > 解说）。
        """
        try:
            from lib import settings as _s

            cap = max(1, int(_s.get("danmaku.reply_per_minute") or 12))
        except Exception:  # noqa: BLE001 - 读不到不封顶
            cap = 60
        if rate <= 6:
            return {"mode": "low", "threshold": 0, "budget": min(cap, max(6, rate + 3)),
                    "pending_max": 20, "merge": 3, "ttl": 40}
        if rate <= 25:
            return {"mode": "mid", "threshold": min(30, 6 + (rate - 6) * 1.5),
                    "budget": min(cap, 12), "pending_max": 10, "merge": 2, "ttl": 30}
        return {"mode": "high", "threshold": 40, "budget": min(cap, 8),
                "pending_max": 6, "merge": 1, "ttl": 12}


    def _must_reply(self, content: str) -> bool:
        """高人流下只回这些：点名/提问/点歌。"""
        text = str(content or "")
        if matcher:
            try:
                if matcher.mentions_self(text) or matcher.song_trigger(text):
                    return True
            except Exception:
                pass
        if "?" in text or "？" in text:
            return True
        return any(word in text for word in ("大肥鱼", "肥鱼", "在吗", "点歌", "唱"))


    #: 被点名/提问后「在场」多久（秒）：在场期内的普通弹幕才参与回复。
    #: 参考成熟的 AstrBot 群聊插件（两态：离场只入账、在场才接话）。
    PRESENT_SECONDS = 90.0

    async def _merge_burst(self, nickname: str, text: str):
        """同一人短时间内连发：先挂起，窗口结束后合并成一段再提交。

        通用群聊做法（docs/消息回复通用优化提示.md 第 8 条）：同一发送者在窗口内
        连发多条，应该当成一段话处理，而不是逐条打断、逐条回复。
        返回合并后的文本；如果这条已经被并进前一条的窗口，返回 None 表示放弃本次提交。
        """
        try:
            window = float(self.config.get("danmaku.merge_window", 0.5) or 1.0)
        except Exception:
            window = 0.5
        window = max(0.0, min(3.0, window))
        if window <= 0:
            return text
        bursts = getattr(self, "_bursts", None)
        if bursts is None:
            bursts = self._bursts = {}
        now = time.monotonic()
        entry = bursts.get(nickname)
        if entry and now - entry["last"] <= window:
            entry["texts"].append(text)
            entry["last"] = now
            return None
        bursts[nickname] = {"texts": [text], "last": now}
        await asyncio.sleep(window)
        entry = bursts.pop(nickname, None) or {"texts": [text]}
        texts = entry["texts"]
        if len(texts) > 1:
            logger.info("[douyin_live] 同一人连发 %d 条，合并成一段", len(texts))
        return "；".join(texts)

    def _at_others(self, text: str) -> bool:
        """这条是不是在 @ 别人（观众之间互相喊话）。

        观众 @ 别人是在跟那个人说话，不该插嘴；@ 它喊「大肥鱼」的照常算叫它。
        """
        import re as _re
        people = _re.findall(r"@([^\s@，。！？,!.?]{1,20})", str(text or ""))
        if not people:
            return False
        return not any(x in ("大肥鱼", "肥鱼", "主播", "你") for x in people)


    def _accept_danmaku(self, nickname: str, content: str, rate: int,
                        affinity: dict | None = None) -> bool:
        """决定这条要不要回：先看在场状态，再看分数和动态预算。

        以前人少就全回，结果没人叫它也接话、什么话题都凑；
        参考成熟 QQ 群机器人的两态：离场时普通消息只入账，被点名/提问才进场，
        在场期内的普通弹幕才参与回复（2026-11-10）。
        """
        now = time.time()
        present_until = float(getattr(self, "_present_until", 0.0) or 0.0)
        must = self._must_reply(content)
        if must:
            self._present_until = now + self.PRESENT_SECONDS      # 被点名：进场并刷新在场期
        elif now > present_until:
            logger.info("[douyin_live] 离场，普通弹幕只入账：%s", content[:24])
            return False
        self._reply_times = [t for t in getattr(self, "_reply_times", []) if now - t <= 60]
        policy = self._traffic_policy(rate)
        if policy["mode"] == "low":
            return True
        # 高人流：闲聊直接跳过，只回点名/提问/点歌
        if policy["mode"] == "high" and not self._must_reply(content):
            logger.info("[douyin_live] 高人流，只回点名的（跳过）：%s", content[:24])
            return False
        threshold, budget = int(policy["threshold"]), int(policy["budget"])
        backlog = self._speech_queue.qsize() if hasattr(self, "_speech_queue") else 0
        if backlog >= 2:
            threshold = min(80, threshold + 10)
        score = self._score_danmaku(nickname, content, affinity)
        if score < threshold:
            logger.info("[douyin_live] 跳过（分 %d < %d，人流 %d）：%s", score, threshold, rate, content[:24])
            return False
        if len(self._reply_times) >= budget:
            logger.info("[douyin_live] 跳过（一分钟已回 %d/%d 条）：%s", len(self._reply_times), budget, content[:24])
            return False
        return True


    def _mark_replied(self) -> None:
        self._reply_times = [t for t in getattr(self, "_reply_times", []) if time.time() - t <= 60]
        self._reply_times.append(time.time())


    def _qq_like(self) -> bool:
        """和 QQ 群完全同一条处理链路：不加屏幕/在放/版权这些额外提示。"""
        try:
            return bool(self.config.get("live_like_qq", True))
        except Exception:
            return True


    def _worth_session(self, chat: int, gift_diamond: int, score: float, last: float) -> bool:
        """值不值得给这个人单开一份会话。

        四个条件同时满足才算值得：
        1) 分数够 200；
        2) 礼物钱盖得住他聊出来的 token 成本（一轮按一分钱估、10 钻约 1 元）；
        3) 至少聊过 30 条——防止随手送个礼物、从不互动的也占一份会话；
        4) 最近 60 天还来过——超过 60 天的会话直接清理，不是留着不给。
        """
        if not self.PER_USER_SESSIONS:
            return False
        if chat < self.SESSION_MIN_CHAT or score < self.SESSION_SCORE:
            return False
        if not last or time.time() - float(last) > self.SESSION_ACTIVE_DAYS * 86400:
            return False
        if gift_diamond <= 0:
            return False
        return gift_diamond * self.YUAN_PER_DIAMOND >= chat * self.COST_PER_EXCHANGE


    def _buffer_pending(self, nickname: str, content: str, text: str, channel: str = "live",
                        affinity: dict | None = None) -> None:
        """忙的时候把消息存进缓冲。主播和观众同一优先级，靠打分 + 等待时间决定先后。"""
        score = self._score_danmaku(nickname, content, affinity)
        now = time.time()
        policy = self._traffic_policy(len(getattr(self, "_recent", [])))
        ttl = float(policy["ttl"])
        # 过期的直接丢：宁可少回一条，也别攒成一坨然后一次性念一大段
        before = len(self._pending)
        self._pending = [it for it in self._pending if now - float(it.get("ts") or 0) <= ttl]
        if len(self._pending) != before:
            logger.info("[douyin_live] 缓冲里超时的丢掉 %d 条（%s 档，%d 秒）",
                        before - len(self._pending), policy["mode"], int(ttl))
        self._pending.append({"nickname": nickname, "text": text, "score": score,
                              "channel": channel, "ts": now})
        limit = int(policy["pending_max"])
        if len(self._pending) > limit:
            self._pending.sort(key=self._pending_rank, reverse=True)
            dropped = self._pending[limit:]
            self._pending = self._pending[:limit]
            logger.info("[douyin_live] 缓冲满了（%s 档上限 %d），丢掉 %d 条低分消息",
                        policy["mode"], limit, len(dropped))


    @staticmethod
    def _pending_rank(item) -> float:
        """排序分 = 内容分 + 等待时间（每秒加 1，封顶 40），防止老消息被一直压着。"""
        waited = time.time() - float(item.get("ts") or 0)
        return float(item.get("score") or 0) + min(40.0, waited)


