# -*- coding: utf-8 -*-
"""中台冒烟测试：健康、点歌、播放、进度、音量、跳过、封面、历史。

用法：python tests/smoke.py
退出码 0 表示全部通过。

测试纪律（AGENTS.md 29）：不写死歌名，从当前背景歌单随机取一首；
先关背景歌单自动播放，避免它抢在点歌前面，让“进入播放/回放”误判。
"""

import json
import os
import random
import sys
import time
import urllib.parse
import urllib.request

BASE = os.environ.get("PYMSS_HUB", "http://127.0.0.1:8897")
failures = []


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def post(path, body=None):
    request = urllib.request.Request(BASE + path, data=json.dumps(body or {}).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check(name, condition, detail=""):
    print(("PASS " if condition else "FAIL ") + name + (" " + str(detail) if detail else ""))
    if not condition:
        failures.append(name)


def pick_song():
    """从背景歌单随机取一首；歌单没歌就退回一个固定名，保证测试能跑。"""
    try:
        data = get("/ambient/songs")
        names = [s.get("name") for s in (data.get("songs") or []) if s.get("name")]
        if names:
            return random.choice(names)
    except Exception:
        pass
    return "测试曲目"


health = get("/health")
check("健康接口", health.get("ok") is not None, health)

# 关掉背景歌单，避免它抢播；记下原状态，结束时恢复
ambient_before = get("/ambient")
was_enabled = bool(ambient_before.get("enabled"))
post("/ambient", {"enabled": False})

# 等播放器真的空下来再点歌：背景歌单刚排进去的那首还会跑一轮，
# 不等就会「点歌后要等两三分钟才轮到」，把「进入播放」误判成失败（2026-11-01 实测 123 秒才轮到）。
settled = False
for _ in range(20):
    if (get("/state").get("current") or {}) is None and not (get("/state").get("queue") or []):
        settled = True
        break
    post("/skip")
    time.sleep(1.5)

song = pick_song()
print("测试歌：" + song)

if not settled:
    print("注意：播放器一直有歌在放，点歌可能要排队")
result = post("/submit", {"song": song, "user": "冒烟测试", "mode": "original", "priority": 600})
check("提交点歌", result.get("ok") is True, result)

start = time.time()
playing = False
while time.time() - start < 120:
    state = get("/state")
    current = (state.get("current") or {}).get("song")
    if current == song:
        playing = True
        break
    time.sleep(2)
check("进入播放", playing, get("/state").get("current"))

progress = {}
for _ in range(15):
    progress = get("/progress")
    if progress.get("duration", 0) > 0:
        break
    time.sleep(1)
check("进度接口", progress.get("duration", 0) > 0 and progress.get("elapsed", 0) >= 0, progress)

# 音量：记下用户原来的基础音量，测完必须还原（测试不许改用户设置）
volume_before = get("/volume").get("volume", 0.7)
volume = post("/volume", {"value": 0.4})
check("音量接口", volume.get("ok") is True, volume)

art = get("/art?q=" + urllib.parse.quote(song))
check("封面歌词", bool(art.get("cover")) and len(art.get("lines") or []) > 0,
      {"cover": bool(art.get("cover")), "lines": len(art.get("lines") or [])})

history = get("/history")
check("历史接口", isinstance(history.get("items"), list), len(history.get("items") or []))

replay = post("/replay", {"song": song})
check("历史回放接口", replay.get("ok") is True, replay)

# 回放是异步的：核心要求是“不进待播队列”，能否真正解析出音频取决于网易云，
# 不把它当失败条件；只要求当前歌要么还是回放歌、要么已经空出来。
queued = None
current = None
for _ in range(8):
    time.sleep(1)
    state = get("/state")
    current = (state.get("current") or {}).get("song")
    queued = state.get("queue")
    if current is None or current == song:
        break
queue_has_song = any((item or {}).get("song") == song for item in (queued or []))
check("回放不占队列", not queue_has_song and current in (None, song),
      {"current": current, "queued": queued})

post("/skip")
time.sleep(2)
for _ in range(10):
    if get("/state").get("current") is None:
        break
    time.sleep(1)
check("跳过生效", get("/state").get("current") is None, get("/state").get("current"))

post("/volume", {"value": volume_before})
print("音量已还原：" + str(volume_before))

if was_enabled:
    post("/ambient", {"enabled": True})

print("\n结果：" + ("全部通过" if not failures else "失败 " + ", ".join(failures)))
sys.exit(0 if not failures else 1)
