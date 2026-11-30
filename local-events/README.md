# local-events（可选）：直接读音箱本地 ASR 事件

录音箱 `/tmp/mico_aivs_lab/{event,instruction}.log` 的增量字节，解析 `RecognizeResult(is_final)` 与
`Speak`/`SpeakStream`，按 `dialog_id` 配对后通过 HTTP 暴露。插件用它替代 1s 云端轮询。

## 实测（2026-11-30，客厅说话 → 餐厅识别）

- 问句识别完成 → 插件投递：290–523 ms（含 300ms 拉取间隔）
- 对照：云端轮询路径 1s 起，云端记录到手还要 100–300ms，通常 6–10 秒才看到记录
- 本地拿到的是一条完整对话：`query` 为用户话术，`answer` 为小爱回答

## 接口

    GET /health                      -> {ok, seq, devices}
    GET /events?after=N&wait=0.5     -> {ok, seq, events:[{seq, device_id, dialog_id, kind, query, answer, ts}]}

`kind=query` 是问句（识别完成即发）；`kind=answer` 是回答（仅展示）。

## 部署

1. `watcher.py` + `devices.json` + `token.txt`(600) + `pass.txt`(600) 放同一目录。
2. systemd：`ExecStart=/usr/bin/python3 /path/watcher.py`，`Restart=always`。
3. 插件配置：`local_events: {enabled, url, token, poll_ms}`。

## 边界

- 依赖厂商内部日志，固件升级可能改名或消失；插件侧有 60 秒健康闸门，本地无事件自动回云端轮询。
- `/tmp` 是内存文件系统，重启后从空开始；首块历史内容会被丢弃，避免重放旧对话。
- 只读：不向设备写入、不执行控制命令。
