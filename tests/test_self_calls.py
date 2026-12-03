# -*- coding: utf-8 -*-
"""静态检查：`self.xxx(...)` 调用的方法，必须在「当前类或它继承的仓库内基类」里定义。

2026-11-13 踩过两次：
1. `_screen_look_sync` 在重构时被并进 `look_screen`，适配器调用直接 AttributeError；
2. 补这个方法时插错了类——落进 `DouyinLivePlugin`，而调用方是 `DouyinLiveAdapter`，
   两个类互不继承，照样 AttributeError，而且全局扫「有没有定义」完全查不出来。

所以这里按类检查归属：本类没定义，就去它继承的、本仓库里定义的基类里找。
基类不在本仓库（AstrBot 的 Platform、Star 等）就放宽，不误报。
属性赋值（`self.x = ...`）算已知名字。
"""
import ast
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {"tests", "__pycache__", ".git", "services"}

#: AstrBot 基类/动态注入的属性，本仓库里找不到定义属于正常
ALLOW = {
    "commit_event", "get_platform_name", "get_extra", "set_extra", "unified_msg_origin",
    "context", "config", "metadata", "bot", "adapter", "send", "stop_event",
    "set_result", "plain_result", "get_platform_id", "session_id", "message_obj",
    "html_render", "text_to_image", "put", "get", "items", "keys", "values",
    "warn", "info", "debug", "error", "exception", "warning", "critical", "log",
    "decode", "encode", "strip", "split", "replace", "format", "join", "append",
    "add", "update", "copy", "pop", "setdefault", "getattr", "setattr", "hasattr",
    "startswith", "endswith", "lower", "upper", "count", "find", "read", "write",
    "close", "flush", "seek", "tell", "acquire", "release", "notify", "wait",
    "run", "start", "join_thread", "is_alive", "terminate", "kill", "poll",
}


def collect():
    classes = {}        # 类名 → {"methods": set, "bases": [...], "calls": [(file,line,attr)]}
    module_defs = set()
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(base, name)
            try:
                tree = ast.parse(open(path, encoding="utf-8").read())
            except SyntaxError as error:
                print(f"语法错误 {path}: {error}")
                continue
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    module_defs.add(node.name)
            for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
                info = classes.setdefault(
                    cls.name, {"methods": set(), "attrs": set(), "bases": [], "calls": []})
                info["bases"] = [ast.unparse(b) for b in cls.bases]
                for item in cls.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        info["methods"].add(item.name)
                # 属性可能在任意方法里赋值（self._danmaku_pool = ...），全类扫一遍
                for node in ast.walk(cls):
                    if isinstance(node, ast.Assign):
                        targets = node.targets
                    elif isinstance(node, ast.AnnAssign):
                        targets = [node.target]
                    else:
                        continue
                    for t in targets:
                        if (isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name)
                                and t.value.id == "self"):
                            info["attrs"].add(t.attr)
                        elif isinstance(t, ast.Name) and t in cls.body:
                            pass
                # 类常量（VOICE_DIRECT_BLOCK_RE = ...）也算这个类的可用名字
                for item in cls.body:
                    if isinstance(item, ast.Assign):
                        for t in item.targets:
                            if isinstance(t, ast.Name):
                                info["attrs"].add(t.id)
                # 所有 self.xxx 的访问都记：方法既可能被调用，也可能被当值传出去
                # （syncio.to_thread(self._screen_look_sync) 就是后者，只扫 Call 会漏）。
                for node in ast.walk(cls):
                    if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                            and node.value.id == "self"):
                        info["calls"].append((name, node.lineno, node.attr))
    return classes, module_defs


def resolve(name: str, classes: dict, seen=None) -> tuple[set, bool]:
    """返回 (这个类实际可用的方法名, 是否连到了仓库外基类)。

    两个方向都要算：
    - 往上：它继承的仓库内基类（子类能用父类的方法）；
    - 往下：继承它的类（这是 mixin 的用法——DanmakuMixin 里的 self._hub_base()
      实际由宿主 DouyinLiveAdapter 提供）。
    """
    seen = seen or set()
    if name in seen or name not in classes:
        return set(), True
    seen.add(name)
    info = classes[name]
    known = set(info["methods"]) | set(info["attrs"])
    external = False
    for base in info["bases"]:
        short = base.split(".")[-1].split("[")[0]
        if short in classes:
            more, ext = resolve(short, classes, seen)
            known |= more
            external = external or ext
        else:
            external = True
    for other, other_info in classes.items():
        if other == name:
            continue
        for base in other_info["bases"]:
            short = base.split(".")[-1].split("[")[0]
            if short == name:
                more, _ = resolve(other, classes, seen)
                known |= more
    return known, external


def main() -> int:
    classes, module_defs = collect()
    problems = []
    for cname, info in classes.items():
        known, external = resolve(cname, classes)
        for filename, line, attr in info["calls"]:
            if attr in known or attr in ALLOW or attr in module_defs:
                continue
            problems.append(f"{filename}:{line}  {cname}.self.{attr}()")
    if problems:
        print(f"self 调用找不到定义：{len(problems)} 处")
        for item in sorted(set(problems)):
            print("  " + item)
        return 1
    print(f"self 调用全都有归属（{len(classes)} 个类）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
