"""回归测试：连接池按线程隔离，且半死连接（fp=None）要自动换新。

2026-11-15 首例：复用的 keep-alive 连接偶发半死，getresponse() 返回的 fp 为 None，
读流时在 http.client 内部炸 `'NoneType' object has no attribute 'peek'`。
2026-11-19 定因：池原来是 (scheme, host, port) 全局共用，主播直连和弹幕直连同时跑
时两个线程抢同一条 HTTPConnection。日志实测 68 次失败，每次失败前 100~400ms 都
有第二条「[直连] 请求」。

跑法：
    & "D:\\大肥鱼直播控制台\\third_party\\AstrBot\\venv\\Scripts\\python.exe" -X utf8 tests\\test_voice_direct_pool.py
"""
from __future__ import annotations

import importlib.util
import os
import sys
import threading
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
SOURCE = os.path.join(PLUGIN, "voice_direct.py")


def _load():
    if PLUGIN not in sys.path:
        sys.path.insert(0, PLUGIN)   # voice_direct 里 import 了 plugin_state 等同级模块
    spec = importlib.util.spec_from_file_location("voice_direct_pool_test", SOURCE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as error:  # noqa: BLE001 - 缺依赖时直接报出来，别装作通过
        raise SystemExit(f"加载 voice_direct.py 失败：{error}") from error
    return module


class FakeResponse:
    def __init__(self, has_fp: bool):
        self.fp = object() if has_fp else None


class FakeConn:
    def __init__(self, response, log):
        self._response = response
        self._log = log
        self.closed = False

    def request(self, method, path, body=None, headers=None):
        self._log.append("request")

    def getresponse(self):
        self._log.append("getresponse")
        return self._response

    def close(self):
        self.closed = True
        self._log.append("close")


def main() -> int:
    module = _load()
    mixin = module.VoiceDirectMixin
    failures: list[str] = []
    parts = urllib.parse.urlparse("http://example.com")

    # 1) 半死连接（fp=None）必须关闭并换新，不能把 peek 错误抛出去
    log: list[str] = []
    bad = FakeConn(FakeResponse(False), log)
    good = FakeConn(FakeResponse(True), log)

    class Probe(mixin):
        def __init__(self):
            self._pool = {}
            self._made = []

        @staticmethod
        def _conn_alive(conn):
            # 故意说旧连接还活着，模拟「探活没发现、真读才炸」
            return True

    probe = Probe()
    key = Probe._pool_key(parts)
    probe._pool[key] = bad

    import http.client

    original = http.client.HTTPConnection

    def factory(host, port, timeout=None):
        probe._made.append((host, port))
        return good

    http.client.HTTPConnection = factory
    try:
        try:
            response = probe._pooled_open("http://example.com", b"{}", {})
        except Exception as error:  # noqa: BLE001 - 这里不该抛
            response = None
            failures.append(f"坏连接时应该自动换新连接，实际抛了：{type(error).__name__}: {error}")
        if response is not None and getattr(response, "fp", None) is None:
            failures.append("返回的仍然是 fp=None 的坏响应")
        if not bad.closed:
            failures.append("坏连接没有被关闭")
        if not probe._made:
            failures.append("没有重建连接")
        if probe._pool.get(key) is not good:
            failures.append("池子里没有换成新连接")
    finally:
        http.client.HTTPConnection = original

    # 2) 并发：不同线程必须拿到不同的池键，否则又会共用一条连接
    keys: dict[str, tuple] = {}
    barrier = threading.Barrier(2)

    def grab(name: str) -> None:
        barrier.wait()
        keys[name] = Probe._pool_key(parts)

    threads = [threading.Thread(target=grab, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if keys.get("a") is None or keys.get("b") is None:
        failures.append("两个线程没有都拿到池键")
    elif keys["a"] == keys["b"]:
        failures.append("不同线程拿到了同一个池键，仍会共用一条连接（peek 崩溃会复发）")
    if len(key) < 4:
        failures.append("池键里没有线程标识，无法按线程隔离")

    if failures:
        print("失败：")
        for item in failures:
            print(" -", item)
        return 1
    print("PASS 半死连接会换新；连接池按线程隔离（并发直连不再抢同一条连接）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
