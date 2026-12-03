# INSTALL_AGENT · 给 AI 的安装检查清单

按顺序做，每步给出结论，不要跳步。

1. 确认 AstrBot 版本 >= 4.16，插件目录存在 `main.py` 与 `metadata.yaml`。
2. 安装依赖：`pip install -r requirements.txt`。
3. 确认 ffmpeg / ffplay / ffprobe 在 PATH。
4. 配置：`config.py` 是默认值入口，实际值放 `data/config.json`（或环境变量 `PYMSS_*`）。至少确认 `hub_port`、`netease_api`、`douyin_room_id`。
5. 启动中台：`python hub.py`，确认 8897 在监听。抓弹幕、队列、媒体、弹幕 WebSocket 全在这一个进程里，**不要再单独启动 queue_svc / media_watch / capture_ws / relay**。
6. 自检：`http://127.0.0.1:8897/health` 返回 `ok: true`、`last_event` 在涨；`/state` 能返回队列。
7. 需要唱歌时，确认翻唱中间层 3333 与 RVC 7897 可用；需要封面歌词，确认网易云接口 3003 可用。
8. 需要记忆检索时，启动 `python embed_server.py`，确认 8899 在监听。
9. 启动控制台 `python 控制台.py`，服务区应显示中台运行中。
10. AstrBot 里启用平台「抖音直播」，`relay_url` 填 `ws://127.0.0.1:8897/ws`（中台与弹幕 WS 同端口）。
11. 注意：热重载插件只移除适配器、不会重建，重载后要重新启用一次该平台（或在 AstrBot 面板里保存一次平台配置）才会重新连接。
12. 自检：弹幕发一条「点歌 晴天」，`/state` 应出现该歌；AstrBot 日志应出现 `[抖音直播:GroupMessage:douyin_live!...]`。
13. 报告每步结果，失败的步骤给出错误原文，不要猜。
