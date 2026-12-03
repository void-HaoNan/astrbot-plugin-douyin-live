"""插件侧的气泡策略：优先级 + 时长（0.9.298）。

**中台 `lib/policy.py` 是唯一真相**，这份是跨进程副本——改数字时两边一起改。

为什么不能直接 import 中台那份（2026-11-12 实测）：
插件跑在 AstrBot 的解释器里，那里 `import lib` 会解析成
`Python312\\Lib\\site-packages\\win32\\lib` 这个**命名空间包**（Windows 大小写不敏感），
于是 `from lib import policy` 必定 ModuleNotFoundError。旧代码用 `except` 把它吞了，
插件一直悄悄用兜底数字（主播 5 / 观众 4），跟中台的 6 / 3 根本不是一套。
"""

BUBBLE_HOST = 6      # 主播对话 / AI 回复：最高，立刻顶
BUBBLE_GIFT = 5      # 礼物感谢
BUBBLE_REQUEST = 4   # 点歌结果 / 排队提示
BUBBLE_VIEWER = 3    # 普通观众弹幕（可合并）
BUBBLE_COMMENTARY = 2  # 游戏解说 / 空闲互动（中台写，插件侧留同号避免看代码时对不上）
BUBBLE_WELCOME = 1   # 欢迎
BUBBLE_SYSTEM = 0    # 系统状态

#: 默认系数：最短 8 秒，每个字 320 毫秒，最长 60 秒
DEFAULT_BASE_MS = 8000
DEFAULT_PER_CHAR_MS = 320
DEFAULT_MAX_MS = 60000


def bubble_ttl(text: str, base_ms: int = DEFAULT_BASE_MS,
               per_char_ms: int = DEFAULT_PER_CHAR_MS,
               max_ms: int = DEFAULT_MAX_MS) -> int:
    """按字数算气泡显示时长（毫秒）。"""
    value = len(str(text or "")) * per_char_ms
    return max(base_ms, min(max_ms, value))


def speech_ttl(text: str, per_char_ms: int = 180, tail_ms: int = 900,
               min_ms: int = 3000, max_ms: int = DEFAULT_MAX_MS) -> int:
    """按语速估算这句话念完要多久，气泡跟语音对齐。"""
    value = len(str(text or "")) * per_char_ms + tail_ms
    return max(min_ms, min(max_ms, value))
