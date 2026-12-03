"""文本识别算法层：短语匹配（Aho-Corasick）+ 模糊匹配（RapidFuzz）+ 拼音。

不再用 `if word in text` 这种写法。三类算法分工：
1. Aho-Corasick：几百个触发词、别名一次扫描命中，微秒级；
2. RapidFuzz：字形相近的错字、少字、多字，毫秒级；
3. pypinyin：同音字（大飞鱼 / 大肥鱼），毫秒级。

对外只暴露几个函数，调用方不关心底层用了哪一种。
"""

from __future__ import annotations

import re
import unicodedata

try:
    import ahocorasick
except Exception:  # pragma: no cover
    ahocorasick = None

try:
    from rapidfuzz import fuzz
except Exception:  # pragma: no cover
    fuzz = None

try:
    from pypinyin import lazy_pinyin
except Exception:  # pragma: no cover
    lazy_pinyin = None

_T2S = str.maketrans({"魚": "鱼", "麼": "么", "嗎": "吗", "們": "们", "說": "说", "聽": "听",
                      "這": "这", "點": "点", "會": "会", "為": "为", "個": "个", "來": "来",
                      "車": "车", "開": "开", "關": "关", "聲": "声", "誰": "谁"})

_PUNCT = re.compile(r"[\s\u3000,，。.、!！?？:：;；'\"“”‘’《》〈〉【】()（）\[\]{}~～`·\-—_/\\|]+")


def normalize(text: str) -> str:
    """全角转半角、去标点和空格、统一小写；匹配都在这上面做。"""
    text = unicodedata.normalize("NFKC", str(text or "")).translate(_T2S).lower()
    return _PUNCT.sub("", text)


def pinyin_key(text: str) -> str:
    if lazy_pinyin is None:
        return ""
    try:
        return "".join(lazy_pinyin(normalize(text)))
    except Exception:
        return ""


class PhraseMatcher:
    """一批短语的快速命中器：Aho-Corasick 精确命中 + RapidFuzz 近似命中。"""

    def __init__(self, phrases, fuzzy_threshold: float = 82.0):
        self.phrases = [p for p in dict.fromkeys(phrases) if p]
        self.norm = {p: normalize(p) for p in self.phrases}
        self.threshold = fuzzy_threshold
        self._auto = None
        if ahocorasick is not None:
            auto = ahocorasick.Automaton()
            for phrase, key in self.norm.items():
                if key:
                    auto.add_word(key, phrase)
            auto.make_automaton()
            self._auto = auto

    def exact(self, text: str) -> list[str]:
        body = normalize(text)
        if not body:
            return []
        hits: list[str] = []
        if self._auto is not None:
            for _end, phrase in self._auto.iter(body):
                if phrase not in hits:
                    hits.append(phrase)
            return hits
        for phrase, key in self.norm.items():  # 没装 ahocorasick 时的退化实现
            if key and key in body:
                hits.append(phrase)
        return hits

    def fuzzy(self, text: str, limit: int = 3) -> list[tuple[str, float]]:
        if fuzz is None:
            return []
        body = normalize(text)
        if not body:
            return []
        scored = []
        for phrase, key in self.norm.items():
            if not key:
                continue
            score = max(fuzz.partial_ratio(body, key), fuzz.ratio(body, key))
            if score >= self.threshold:
                scored.append((phrase, float(score)))
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:limit]

    def best(self, text: str) -> tuple[str | None, float]:
        """先精确，再模糊；返回 (命中短语, 0~100 的分)。"""
        hits = self.exact(text)
        if hits:
            return max(hits, key=len), 100.0
        near = self.fuzzy(text, limit=1)
        if near:
            return near[0]
        return None, 0.0

    def any(self, text: str) -> bool:
        return bool(self.exact(text)) or bool(self.fuzzy(text, limit=1))


# ---------------------------------------------------------------- 意图

# 只保留明确的叫法：以前有「大肥」「胖鱼」这种过短的，别人昵称里带鱼也会被当成在叫它
ADDRESS = ["大肥鱼", "肥鱼", "本鱼", "大飞鱼", "肥鱼鱼", "鲸鱼娘"]
QUESTION = ["吗", "呢", "吧", "怎么", "为什么", "什么", "为啥", "咋", "多少", "哪", "谁", "是不是",
            "能不能", "会不会", "有没有", "要不要", "对不对", "好不好", "行不行"]
SONG_WORDS = ["点歌", "点一首", "点首", "点个", "放一首", "放首", "放一下", "放个", "来一首", "来首",
              "来一个", "唱一首", "唱首", "唱一个", "翻唱", "想听", "听一下", "听首", "唱", "放", "点"]
SONG_PLACEHOLDER = {"歌", "首歌", "首", "一首歌", "个歌", "歌呗", "歌吧", "歌呀", "歌儿", "一个", "个"}
STOP_PARTICLES = ["的", "得", "了", "吗", "呢", "啊", "吧", "呀", "嘛", "哦", "噢", "喔"]
QUESTION_SONG = ["什么", "啥", "啥子", "哪个", "哪首", "哪一首", "不知道", "随便", "都行", "你看着办"]
SENTENCE_MARK = re.compile(r"[，。？！,.?!；;：:]")

_ACTION_TABLE = {
    "pause": ["暂停", "停一下", "停一停", "别放了", "先停", "停下", "停", "暂停一下"],
    "resume": ["继续", "接着放", "接着播", "继续放", "接着唱", "接着来"],
    "skip": ["下一首", "切歌", "切一首", "跳过", "换一首", "换歌", "下一曲", "换一个"],
    "louder": ["大声", "大声点", "音量加", "音量调大", "响一点", "响点", "调大", "大点声"],
    "quieter": ["小声", "小声点", "音量减", "音量调小", "轻一点", "轻点", "调小", "小点声"],
    "ask": ["点什么歌", "点啥歌", "想听什么", "听什么歌", "点什么", "问一下"],
}

_MATCHERS = {name: PhraseMatcher(words, fuzzy_threshold=(100.0 if name == "ask" else 80.0))
             for name, words in _ACTION_TABLE.items()}
_ADDRESS_M = PhraseMatcher(ADDRESS, fuzzy_threshold=94.0)
_QUESTION_M = PhraseMatcher(QUESTION, fuzzy_threshold=95.0)
_SONG_M = PhraseMatcher(SONG_WORDS, fuzzy_threshold=88.0)
_SONG_QUESTION_M = PhraseMatcher(QUESTION_SONG, fuzzy_threshold=90.0)
_PARTICLE_M = PhraseMatcher(STOP_PARTICLES, fuzzy_threshold=95.0)
# 这些是「在聊唱歌」，不是点歌：老逻辑就是靠它们挡住「大肥鱼唱的？？」
NOT_SONG = ["唱的", "唱得", "唱了", "唱过", "唱歌", "唱起来", "好听", "好听吗", "不错",
            "怎么样", "怎么唱", "唱什么", "放歌", "放点歌", "听歌", "听听", "想听歌",
            "会唱", "能唱", "爱唱", "别唱", "不唱", "点歌吗", "唱的啥", "唱的什么"]
_NOT_SONG_M = PhraseMatcher(NOT_SONG, fuzzy_threshold=100.0)
# 歌名不会以这些字开头（除非用户加了书名号）
_BAD_START = set("的得了过着你我他她它歌听唱说是在有没吗呢啊吧呀嘛很真太不")


def mentions_self(text: str) -> bool:
    """有没有在叫它。模糊阈值放高，避免「肥牛」这种被误认。"""
    return _ADDRESS_M.best(text)[0] is not None


def is_question(text: str) -> bool:
    return _QUESTION_M.best(text)[0] is not None


def song_trigger(text: str) -> str | None:
    hit, _score = _SONG_M.best(text)
    return hit


def score_text(text: str) -> dict:
    """给弹幕打分用的三个维度：叫它、提问、点歌。"""
    return {
        "address": 25 if mentions_self(text) else 0,
        "question": 15 if is_question(text) else 0,
        "song": 20 if song_trigger(text) else 0,
    }


def detect_action(text: str) -> tuple[str | None, float]:
    """识别播放控制动作，返回 (动作, 置信度)。要求置信度高且领先第二名。"""
    body = normalize(text)
    if not body or len(body) > 12:
        return None, 0.0
    best_name, best_score = None, 0.0
    for name, matcher in _MATCHERS.items():
        _hit, score = matcher.best(text)
        if score > best_score:
            best_name, best_score = name, score
    return best_name, best_score


def strip_particles(text: str) -> str:
    name = text.strip()
    changed = True
    while changed and name:
        changed = False
        for particle in STOP_PARTICLES:
            if name.startswith(particle) and len(name) > len(particle):
                name = name[len(particle):]
                changed = True
            if name.endswith(particle) and len(name) > len(particle):
                name = name[:-len(particle)]
                changed = True
        name = name.strip(" 《》〈〉【】\"'")
    return name


def looks_like_song(name: str) -> bool:
    """歌名该长什么样：2~12 个字、没有句末标点、不是问句、不是口头禅。"""
    body = strip_particles(name or "")
    if not body or len(body) > 12:
        return False
    if SENTENCE_MARK.search(body):
        return False
    if _SONG_QUESTION_M.best(body)[0] is not None:
        return False
    if _QUESTION_M.best(body)[0] is not None and len(body) <= 4:
        return False
    return True


def extract_song(text: str) -> str | None:
    """从一句话里抽出歌名：先找点歌动词，再去掉助词，最后判断像不像歌名。"""
    body = (text or "").strip().strip("。！？!?，, ")
    if not body:
        return None
    hit, _score = _SONG_M.best(body)
    if not hit:
        return None
    index = body.find(hit)
    song = body[index + len(hit):] if index >= 0 else body
    song = song.strip(" ：:，,。.、-~～!！《》〈〉【】\"'")
    quoted = "《" in body or "【" in body
    if not quoted and _NOT_SONG_M.exact(body):
        return None
    song = strip_particles(song)
    if not song:
        return ""
    if song in SONG_PLACEHOLDER:
        return ""
    if not quoted and song[0] in _BAD_START:
        return None
    weak = hit in ("唱", "放", "点", "听", "想听", "听一下", "听首", "翻唱")
    if weak and len(song) > 8 and not quoted:
        return None
    return song if looks_like_song(song) else None


def song_similarity(query: str, title: str) -> float:
    """歌名相似度：字形 0.7 + 拼音 0.3，取子串和全串里高的那个。"""
    q, t = normalize(query), normalize(title)
    if not q or not t:
        return 0.0
    if fuzz is None:
        return 100.0 if q == t else 0.0
    shape = max(fuzz.ratio(q, t), fuzz.partial_ratio(q, t))
    pinyin = 0.0
    if lazy_pinyin is not None:
        pq, pt = pinyin_key(query), pinyin_key(title)
        if pq and pt:
            pinyin = max(fuzz.ratio(pq, pt), fuzz.partial_ratio(pq, pt))
    return 0.7 * shape + 0.3 * pinyin


_GIFT_CACHE: dict = {}


def _gift_matcher(names):
    key = tuple(sorted(names))
    matcher = _GIFT_CACHE.get(key)
    if matcher is None:
        matcher = PhraseMatcher(list(key), fuzzy_threshold=96.0)
        _GIFT_CACHE.clear()
        _GIFT_CACHE[key] = matcher
    return matcher


def match_gift(text: str, table: dict, allow_fuzzy: bool = True) -> tuple[str | None, int]:
    """在礼物词表里找这条文本提到的礼物，返回 (礼物名, 价格)。只认两字以上，避免误伤。"""
    names = [name for name in table if name and len(name) >= 2]
    if not names:
        return None, 0
    matcher = _gift_matcher(names)
    hits = matcher.exact(text)
    if not hits and allow_fuzzy:
        near = matcher.fuzzy(text, limit=1)
        hits = [near[0][0]] if near else []
    if not hits:
        return None, 0
    best = max(hits, key=lambda name: (table.get(name, 0), len(name)))
    return best, int(table.get(best, 0) or 0)


def strip_gifts(text: str, table: dict) -> str:
    """把歌名里混进来的礼物词剥掉（礼物词是点歌附带的付费标记）。"""
    result = text
    hits = sorted(_gift_matcher([n for n in table if n and len(n) >= 2]).exact(text),
                  key=len, reverse=True)  # 长词先剥，避免「抖音1号」被「抖音」拆碎
    for name in hits:
        result = result.replace(name, "")
    return result.strip()


def best_song(query: str, titles, threshold: float = 70.0):
    """在候选歌名里挑最像的一个，返回 (歌名, 分数)；不够像返回 (None, 分数)。"""
    best_title, best_score = None, 0.0
    for title in titles:
        score = song_similarity(query, title)
        if score > best_score:
            best_title, best_score = title, score
    if best_title is None or best_score < threshold:
        return None, best_score
    return best_title, best_score
