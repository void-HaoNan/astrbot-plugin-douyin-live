"""身份与事件事实链路静态守门。"""
import io
import os
import sys

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HUB = r"D:\PYMSS-RVC\douyin-live"
failures = []


def check(name: str, ok: bool) -> None:
    if not ok:
        failures.append(name)


def main() -> int:
    cap = io.open(os.path.join(HUB, "capture_ws.py"), encoding="utf-8").read()
    main_py = io.open(os.path.join(PLUGIN, "main.py"), encoding="utf-8").read()
    dan = io.open(os.path.join(PLUGIN, "danmaku.py"), encoding="utf-8").read()

    check("进场事件带 uid", '"uid": _uid_of(user)' in cap)
    check("关注事件也带 uid", cap.count('"uid": _uid_of(user)') >= 2)
    check("welcome 接受 uid", 'async def welcome(self, nickname: str, uid: str = "", source: str = "douyin"' in main_py)
    check("欢迎不查询好感度", "_affinity_visits" not in main_py)
    check("欢迎去重键包含平台身份", 'or (f"{str(source' in main_py)
    check("danmaku 保留 uid", 'uid = str(event.get("uid") or "")' in dan)
    for field in ("source", "viewer_key", "event_id", "session_id", "affinity"):
        check(f"欢迎透传 {field}", f"{field}=" in dan)
    check("去重带 viewer_key", 'viewer_key=event.get("viewer_key")' in dan)
    check("弹幕评分使用事件快照", '_accept_danmaku(nickname, content, rate, affinity=event.get("affinity"))' in dan)
    check("弹幕不再二次查询好感度", "/affinity?platform=" not in dan)

    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("uid 链路：身份与 affinity 快照完整透传，欢迎不再二次查询，检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
