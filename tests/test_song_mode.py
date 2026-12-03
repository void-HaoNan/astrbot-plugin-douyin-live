"""点歌只走中台规则入口，插件不再解析指令或维护旧余额。"""
import io
import os
import sys

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    failures = []
    sources = {
        name: io.open(os.path.join(PLUGIN, name), encoding="utf-8").read()
        for name in ("main.py", "danmaku.py", "plugin_state.py")
    }
    combined = "\n".join(sources.values())
    if "def handle_song_request(" in combined:
        failures.append("旧 handle_song_request 入口仍存在")
    if "GIFT_CREDITS" in combined or "gift_credits.json" in combined:
        failures.append("插件仍保留 GIFT_CREDITS 旧余额")
    if "钻石" in sources["main.py"] or "送一个就唱" in sources["main.py"]:
        failures.append("插件仍保留过期扣费文案")
    if "点歌交给 AstrBot 自己的命令系统和大模型判断" in sources["danmaku.py"]:
        failures.append("主弹幕入口仍让模型决定点歌状态变更")
    if "notice_presenter.present(payload, self)" not in sources["danmaku.py"]:
        failures.append("插件尚未消费中台统一通知")
    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("点歌旧路径清理通过：无插件扣费、旧余额或模型扣费提示")
    return 0


if __name__ == "__main__":
    sys.exit(main())
