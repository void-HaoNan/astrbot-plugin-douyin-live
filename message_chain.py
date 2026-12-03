"""消息链：把弹幕/麦克风/回复规范成结构化片段，再合并、渲染。

通用做法（OneBot v11 / AstrBot 的消息链 + 群聊防抖）：
- 一条消息 = 若干**组件**（文本、表情、图片、@、引用），不是一个拼好的长句；
- 每条带 **发送者**（昵称 + id）和**时间**；
- 同一人连续几秒内的多条消息合并成一段（防抖），避免逐条打断；
- 渲染给模型时用固定短标签：`[弹幕] 昵称：内容`、`[表情 加鸡腿]`、`[回复 昵称：原话]`。

这样模型看到的是一行行「谁、在哪个通道、说了什么」，而不是一段散文。
"""
from __future__ import annotations

import re
import time

#: 同一人连续发言合并的窗口（秒）
MERGE_GAP = 2.0
#: 表情占位：[加鸡腿] / 【狗头】 这种
EMOJI_RE = re.compile(r"[\[【]([^\[\]【】]{1,12})[\]】]")


def split_components(text: str) -> list[dict]:
    """把一段文本拆成组件：普通文本 + 表情。"""
    text = str(text or "")
    parts: list[dict] = []
    cursor = 0
    for match in EMOJI_RE.finditer(text):
        head = text[cursor:match.start()]
        if head.strip():
            parts.append({"type": "text", "text": head})
        parts.append({"type": "emoji", "name": match.group(1)})
        cursor = match.end()
    tail = text[cursor:]
    if tail.strip():
        parts.append({"type": "text", "text": tail})
    if not parts and text.strip():
        parts.append({"type": "text", "text": text})
    return parts


MENTION_RE = re.compile(r"[@＠]([^\s@＠，。！？、：:；;,.!?]{1,20})")


def mention_names(text: str) -> list[str]:
    names = []
    for raw in MENTION_RE.findall(str(text or "")):
        name = raw.strip("、：:；;,.，。!！?？")
        if name and name not in names:
            names.append(name)
    return names[:3]


def sender_label(nickname: str, channel: str = "danmaku", text: str = "",
                 at: list[str] | None = None) -> str:
    fallback = "主播" if channel == "mic" else "观众"
    who = str(nickname or "").strip() or fallback
    who = " ".join(who.replace("：", " ").replace(":", " ").replace("|", " ").split()) or fallback
    targets = mention_names(text) if at is None else [str(name).strip() for name in at if str(name).strip()]
    if targets:
        return f"{who}（艾特 {'、'.join(targets[:3])}）"
    return who


def make(channel: str, nickname: str, text: str, user_id: str = "",
         ts: float | None = None, reply_to: str = "", at: list[str] | None = None) -> dict:
    """构造一条结构化消息（channel: danmaku / mic / reply / system）。"""
    targets = mention_names(text) if at is None else [str(name).strip() for name in at if str(name).strip()]
    return {"channel": str(channel or "danmaku"),
            "sender": str(nickname or ""),
            "sender_id": str(user_id or ""),
            "components": split_components(text),
            "reply_to": str(reply_to or ""),
            "at": targets[:3],
            "ts": float(ts if ts is not None else time.time())}


def merge_burst(items: list[dict], gap: float = MERGE_GAP) -> list[dict]:
    """同一人短时间内的连续消息合并成一条（防抖，通用群聊做法）。

    合并后保留最早的 ts 和全部组件，发送者不变；不是同一个人就各自成条。
    """
    out: list[dict] = []
    for item in items:
        if (out and out[-1]["channel"] == item["channel"]
                and out[-1]["sender"] == item["sender"]
                and item["ts"] - out[-1]["ts"] <= gap):
            merged = out[-1]
            merged["components"] = merged["components"] + item["components"]
            merged["at"] = list(dict.fromkeys(
                (merged.get("at") or []) + (item.get("at") or [])))[:3]
            continue
        out.append({"channel": item["channel"], "sender": item["sender"],
                    "sender_id": item.get("sender_id") or "",
                    "components": list(item["components"]),
                    "reply_to": item.get("reply_to") or "",
                    "at": list(item.get("at") or []), "ts": item["ts"]})
    return out


def render_one(item: dict) -> str:
    """渲染成一行：`[弹幕] 昵称（艾特 对象）：文本 [表情 x]`。"""
    label = {"danmaku": "弹幕", "mic": "麦克风", "reply": "回复",
             "system": "系统"}.get(item.get("channel") or "", "消息")
    body = []
    for component in item.get("components") or []:
        if component.get("type") == "emoji":
            body.append(f"[表情 {component.get('name')}]")
        else:
            body.append(str(component.get("text") or ""))
    text = "".join(body).strip()
    who = sender_label(str(item.get("sender") or ""), str(item.get("channel") or ""),
                       text, item.get("at"))
    head = f"[{label}] {who}："
    if item.get("reply_to"):
        head = f"[回复 {item['reply_to']}] " + head
    return head + text


def render(items: list[dict], limit: int = 20) -> str:
    """渲染一批（按时间顺序），只取最后 limit 条。"""
    return "\n".join(render_one(item) for item in list(items)[-max(1, int(limit)):])
