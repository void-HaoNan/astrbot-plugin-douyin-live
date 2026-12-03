"""麦克风「说完再回」的判定：攒连续几段 ASR，停顿够了合并成一句。

为什么要它：主播一句话常被 ASR 切成好几段（「喂鱼去了」「呵呵呵呵」「不是这个人吗」），
以前每段都触发一次回复，语音队列堆着念旧话，观众听到的是一堆半截回复。

判定规则：
- 最后一段之后安静够 MIC_SILENCE_GAP（1.4 秒）→ 认为说完了；
- 或者从第一段算起已经 MIC_MAX_SPAN（9 秒）→ 强制说完，别一直攒。
"""
from __future__ import annotations

#: 最后一段之后安静这么久，算一句说完
# 2.5 → 1.8：说完到提交省 0.7 秒；再低容易把一句话切两半
# 实测主播停顿：平均 1.54 秒、中位 1.50（813 个样本）；用户定 1.6
MIC_SILENCE_GAP = 1.6
#: 每分钟最多回几条麦克风（超了就攒着不回）
MIC_REPLIES_PER_MINUTE = 6
#: 两条麦克风回复之间至少隔这么久
MIC_REPLY_COOLDOWN = 4.0
#: 最长攒这么久，防止对方一直说个不停就永远不回
MIC_MAX_SPAN = 12.0


def merge_mic_segments(segments: list) -> str:
    """把连续几段 ASR 结果合成一句：去空白、去完全重复、去前缀重复。"""
    out = ""
    for raw in segments or []:
        piece = str(raw or "").strip(" ，,。.!！?？")
        if not piece:
            continue
        if not out:
            out = piece
            continue
        if piece == out or out.endswith(piece):
            continue
        if piece.startswith(out):
            out = piece          # 后一段是前一段的延长版
            continue
        out = out + "，" + piece
    return out[:200]


def decide_flush(now: float, first: float, last: float,
                 silence_gap: float = MIC_SILENCE_GAP,
                 max_span: float = MIC_MAX_SPAN) -> str:
    """该不该把攒着的话合并发出去：返回 quiet / span / wait。"""
    if now - float(last or 0) >= silence_gap:
        return "quiet"
    if now - float(first or 0) >= max_span:
        return "span"
    return "wait"


#: 问句特征：带这些词/标点的按「立刻回」处理，剩下的按闲聊合并
QUESTION_WORDS = ("？", "?", "吗", "呢", "什么", "怎么", "为什么", "多少",
                  "是不是", "能不能", "要不要", "有没有", "哪", "几")


def is_question(text: str) -> bool:
    """这句是不是在问问题。命中的走「优先回」，不命中按闲聊窗口合并。"""
    body = str(text or "")
    return any(word in body for word in QUESTION_WORDS)


def defer_reason(queue_len: int, cap: int, replies_60s: int, per_minute: int,
                 gap: float, cooldown: float) -> str:
    """现在能不能回：能回返回空串，不能回返回原因（queue / per_minute / cooldown）。

    注意：这里只负责「现在回还是先攒着」，调用方**不许丢弃**——
    以前这三种情况直接丢消息，主播说十句只回一句（2026-11-10 实机反馈）。
    """
    if int(queue_len) >= max(1, int(cap)):
        return "queue"
    if int(replies_60s) >= max(1, int(per_minute)):
        return "per_minute"
    if float(gap) < float(cooldown):
        return "cooldown"
    return ""


def merge_deferred(parts: list) -> str:
    """把攒着的几段合成一条：去掉逐条重复，再用逗号连起来（复用攒话的合并规则）。"""
    return merge_mic_segments(parts)

