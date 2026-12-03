"""欢迎/关注静态守门：本地模板、真实快照、无日期臆测。"""
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "main.py")

failures = []


def check(name: str, ok: bool, detail: str = "") -> None:
    if not ok:
        failures.append(f"{name}：{detail}" if detail else name)


def main() -> int:
    text = io.open(SRC, encoding="utf-8").read()

    check("模板挑选带时间桶", "bucket = int(time.time() // 600)" in text)
    check("欢迎只认真实首次", 'facts.get("is_first_visit") is True' in text)
    check("次数必须可信", 'facts.get("visit_count_known") is True' in text)
    check("不再按 last 猜一次", "return 1 if item.get(\"last\") else 0" not in text)
    check("不再二次查询好感度", "def _affinity_visits" not in text)
    check("没有无依据日期文案", "今天也来了" not in text and "这两天挺勤" not in text)
    check("中性模板仍在", '"进来坐", "随便坐", "自己找地儿坐"' in text)
    check("名字清洗保留字母", 'if ch.isalnum() or "一" <= ch <= "鿿"' in text)
    check("名字不会再被砍成纯数字", 'or ch.isdigit())' not in text)
    check("首次模板池保留", "眼生，给你留个座" in text and "生面孔，进来暖和暖和" in text)
    check("关注模板池保留", "这就算入伙了" in text and "是自家人了" in text)
    check("关注不调用模型", 'text = await self._interaction_say("follow"' not in text)
    check("礼物不调用模型", 'text = await self._interaction_say("gift"' not in text)
    check("欢迎不调用模型", 'text = await self._interaction_say("welcome"' not in text)
    check("旧模型欢迎入口已删除", "_interaction_say" not in text and "_install_interaction_hook" not in text)
    check("礼物熟客读快照", 'slot.get("gift_battery")' in text)

    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("欢迎/关注：本地模板、事实门控、无日期臆测、快照礼物累计，检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
