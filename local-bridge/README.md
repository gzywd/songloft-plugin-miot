# local-bridge（可选）：让控制链路走局域网

插件默认把每条 ubus 调用发给小米云（api2.mina.mi.com/remote/ubus）。开启本地直连后，
控制与状态查询改为：插件 → 局域网 HTTP → NAS 上的桥 → SSH → 音箱 ubus call，
失败会在 1.2 秒内自动回退云端，播放与鉴权逻辑完全不变。

## 实测（客厅 LX06，2026-11-30）

| 链路 | p50 | 说明 |
|---|---|---|
| 云端（插件端到端，连接复用） | 87 ms | 原路径 |
| 云端（单次冷连接 TLS） | 296 ms | 新建 TLS 的开销 |
| 本地直连 | 18 ms | 桥内 ubus 本身约 8–10 ms |

真实播放验证：player_play_music 经本地通道下发成功（桥内 96 ms），停止 92 ms。

## 部署

1. 复制 bridge.py、devices.json 到 NAS 任意目录，按需装 systemd 服务。
2. devices.json：小米云 device_list 的 deviceID → {name, ip}。
3. 目录内需要 token.txt（随机令牌，600）与 pass.txt（音箱 root 口令，600）。
   音箱根分区是只读 squashfs，放不了 authorized_keys，只能口令认证。
4. 插件配置写入 local_transport：

    { "local_transport": { "enabled": true, "url": "http://NAS:18940", "token": "TOKEN", "timeout_ms": 1200 } }

5. 关闭：把 enabled 改成 false，重启 Songloft 容器即可完全回到云端链路。

## 服务单元

    [Unit]
    Description=MIoT local bridge (Songloft plugin -> LAN ubus)
    After=network-online.target
    Wants=network-online.target

    [Service]
    Type=simple
    User=gzy
    ExecStart=/usr/bin/python3 /path/to/bridge.py
    Restart=always
    RestartSec=3

    [Install]
    WantedBy=multi-user.target

## 边界

- 只放行 path=mediaplayer 且方法以 player_ / get_ / set_ / notify_ / media_control 开头，其它一律 403。
- 登录、设备列表、搜歌、TTS 仍走小米云。
- 音频流本来就由 NAS 经局域网推给音箱，音质与此无关。
