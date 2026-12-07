# 局域网协议 v0

设备与本机后台之间的唯一协议。固件 `lan_link` 和后台 `gateway` 都按本文实现，改协议先改本文。

## 连接

- 传输：WebSocket，明文 `ws://`。POC 只在受信家庭局域网使用。
- 地址：设备配置里写后台的 mDNS 主机名，默认 `ws://<Mac 主机名>.local:8765/device`。macOS 自带 Bonjour，会广播本机主机名；设备用 ESP-IDF `mdns` 组件解析。这样换网络、换 IP 都不用改设备配置。主机名在 Mac 的「系统设置 → 通用 → 共享 → 本地主机名」查看。
- 一台设备一条连接。断线后设备每 2 秒重连一次。

## 帧类型

- **文本帧**：控制消息，UTF-8 JSON，必有 `type` 字段。
- **二进制帧**：音频，PCM int16 小端，单声道，16 kHz。上行每帧 20 ms（640 字节）。下行帧长不固定。

## 控制消息

| type | 方向 | 字段 | 含义 |
| --- | --- | --- | --- |
| `hello` | 设备 → 后台 | `device_id`、`fw_version` | 连上后第一条消息 |
| `session.start` | 设备 → 后台 | `trigger`：`button` / `wake` | 唤醒或按键开门，请求开会话 |
| `session.started` | 后台 → 设备 | `session_id` | 云端会话已建立，设备开始上送音频 |
| `session.end` | 双向 | `reason`：`user` / `idle` / `error` | 结束会话，设备停止上送并回到待机 |
| `interrupt` | 双向 | — | 判定打断。设备收到后立即冲刷播放缓冲并停止出声 |
| `playback.flushed` | 设备 → 后台 | — | 设备已冲刷完毕 |
| `volume` | 后台 → 设备 | `level`：0–100 | 调音量 |
| `ping` / `pong` | 双向 | `ts` | 心跳，每 5 秒一次，15 秒无响应视为断线 |
| `error` | 双向 | `code`、`message` | 错误通知 |

## 规则

- 设备只在 `session.started` 之后、`session.end` 之前上送音频。上送的是 AEC 之后的音频。
- 上行按实时节奏发送，不攒包，不突发。
- 后台下发的音频已重采样到 16 kHz。
- 打断时设备本地先 flush，再发 `interrupt`。不等后台确认。
