"""改完的自检：语法 + 类结构（对照线上那份没改过的插件）。

规则：**方法不许无故消失**（类被截断是踩过的坑）；新增方法允许，会打印出来对账。
有意删掉的方法登记在 ALLOWED_REMOVED 里，删了才不会误报。

跑法：python -X utf8 tools/check_after_edit.py
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

SRC = Path(r"D:\PYMSS-RVC\_ref\douyin-plugin-new")
INST = Path(r"C:\Users\21903\data\plugins\astrbot_plugin_douyin_live")

#: 有意删掉的方法（记忆召回、打断逻辑、插件侧旧点歌扣费入口）
ALLOWED_REMOVED = {"_memory_peek", "_memory_recall", "_memory_supplement",
                   "_memory_carry", "_mem_scope", "_barge_in", "handle_song_request",
                   "_interaction_prompt", "_interaction_say", "_affinity_visits",
                   "_install_interaction_hook", "_refresh_provider_options"}

fails: list[str] = []


def methods(path: Path) -> dict[str, list[str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: dict[str, list[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            out[node.name] = [n.name for n in node.body
                              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return out


def main() -> int:
    for path in sorted(SRC.glob("*.py")):
        try:
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
        except SyntaxError as error:
            fails.append(f"{path.name} 语法错误：{error}")
            continue
    print(f"  ✓ {len(list(SRC.glob('*.py')))} 个模块语法正常")

    if not INST.is_dir():
        print("  . 线上插件目录不存在，跳过结构对比")
    else:
        for name in ("main.py", "speech_queue.py"):
            before, after = methods(INST / name), methods(SRC / name)
            for cls, names in before.items():
                got = after.get(cls)
                if got is None:
                    fails.append(f"{name} 少了类 {cls}")
                    continue
                added = [m for m in got if m not in names]
                missing = [m for m in names if m not in got and m not in ALLOWED_REMOVED]
                if missing:
                    fails.append(f"{name}::{cls} 丢了方法 {missing}")
                if added:
                    print(f"  + {name}::{cls} 新增 {added}")
                print(f"  ✓ {name}::{cls} 方法 {len(names)} → {len(got)}")

    sys.path.insert(0, str(SRC))
    import prompt_contract  # noqa: F401
    print("  ✓ prompt_contract 可以导入")

    if fails:
        print(f"\n失败 {len(fails)} 项：")
        for item in fails:
            print(" -", item)
        return 1
    print("\n插件自检通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
