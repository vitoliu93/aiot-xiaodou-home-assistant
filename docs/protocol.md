# 局域网协议 v0

设备与本机后台之间的唯一协议。固件 `lan_link` 和后台 `gateway` 都按本文实现，改协议先改本文。

## 连接

- 传输：WebSocket，明文 `ws://`。POC 只在受信家庭局域网使用。
- 地址：设备配置里写后台的 mDNS 主机名，默认 `ws://<Mac 主机名>.local:8765/device`。macOS 自带 Bonjour，会广播本机主机名；设备用 ESP-IDF `mdns` 组件解析。这样换网络、换 IP 都不用改设备配置。主机名在 Mac 的「系统设置 → 通用 → 共享 → 本地主机名」查看。
- 一台设备一条连接。断线后设备每 2 秒重连一次。

## 帧类型

- **文本帧**：控制消息，UTF-8 JSON，必有 `type` 字段。
- **二进制帧**：音频，PCM int16 小端，单声道，16 kHz。上行和下行都是 20 ms 一帧（640 字节）；一段回复的最后一帧可以更短。

## 控制消息

| type | 方向 | 字段 | 含义 |
| --- | --- | --- | --- |
| `hello` | 设备 → 后台 | `device_id`、`fw_version`、`reset_reason` | 连上后第一条消息。`reset_reason` 是 `esp_reset_reason()` 的名字，如 `poweron`、`ext`、`sw`、`panic`、`brownout`。按板子上的复位键（RST）和上电一样报 `poweron`；经 USB 烧录或串口工具复位报 `usb`。每次重启，macOS 内核日志里都有一条板子 USB 串口（0x303a/1001）的 `hardware connection lost` |
| `session.start` | 设备 → 后台 | `trigger`：`button` / `wake` / `push`；`ack`：bool，可省略 | 唤醒或按键开门，请求开会话。`push` 表示应后台的 `session.request` 开的会话。`ack: true` 表示设备已在本地播了唤醒应答 |
| `session.request` | 后台 → 设备 | `reason`：`push` | 后台有话要说（如任务做完），请设备开会话。设备在待机时照常发 `session.start`（`trigger: push`），本地点亮屏幕；不在待机就忽略 |
| `session.started` | 后台 → 设备 | `session_id` | 云端会话已建立，设备开始上送音频 |
| `session.end` | 双向 | `reason`：`user` / `idle` / `error` | 结束会话，设备停止上送并回到待机 |
| `interrupt` | 双向 | — | 判定打断。设备收到后立即冲刷播放缓冲并停止出声，并清掉屏幕文字 |
| `reply.text` | 后台 → 设备 | `text`；`role`：`assistant`（省略时）/ `user` / `thinking` | 屏幕文字。`assistant`：正在播放的这段回复，新的一条覆盖旧的，比一屏长时按朗读速度翻页。`user`：云端转写出的用户这句话，显示在屏幕上方，同时清掉上一条回复。`thinking`：`text` 非空表示前台在等工具结果，设备在回复区显示会动的「…」；为空表示等待结束，清掉「…」。回到待机时全部清掉 |
| `playback.flushed` | 设备 → 后台 | — | 设备已冲刷完毕 |
| `volume` | 后台 → 设备 | `level`：0–100 | 调音量。后台收到 `hello` 后按配置 `device.volume` 下发一次 |
| `ping` / `pong` | 双向 | `ts` | 心跳，每 5 秒一次，15 秒无响应视为断线 |
| `error` | 双向 | `code`、`message` | 错误通知 |
| `telemetry` | 设备 → 后台 | 见下文 | 设备状态。连接期间每 10 秒一次，会话结束时补发一次 |

## 设备遥测

`telemetry` 的字段。计数类字段从开机累计，后台自己算差值。设备拿不到的字段省略，后台忽略不认识的字段。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `uptime_s` | int | 开机秒数 |
| `rssi_dbm` | int | Wi-Fi 信号强度 |
| `free_heap` / `min_free_heap` | int | 内部 RAM 当前空闲 / 开机以来最低，字节 |
| `free_psram` | int | PSRAM 当前空闲，字节 |
| `wake_count` | int | 唤醒词触发次数 |
| `button_count` | int | 按键开会话次数 |
| `playback_underruns` | int | 播放缓冲欠载次数：播空后 500 ms 内又来了下行音频，说明是回复中途断流，不是一段回复正常播完 |
| `playback_overflows` | int | 播放缓冲溢出、丢弃下行音频的次数 |
| `playback_buffer_ms` | int | 当前播放缓冲里的音频时长 |
| `uplink_dropped_frames` | int | 上行帧因发送阻塞被丢弃的次数 |
| `ws_reconnects` | int | WebSocket 重连次数 |
| `offline_wakes` | int | 没连上后台时唤醒词或 BOOT 键触发的次数。每次设备播一声「我还没连上电脑，稍等一下。」 |
| `link_ms` | int | 开机到第一次连上后台的毫秒数 |
| `ref_peak` / `mic_peak` | int | 上次遥测以来回采通道 / 麦克风通道的峰值（AEC 之前，满幅 32767） |
| `ref_rms` | int | 上次遥测以来喇叭播放期间回采通道的 RMS；没播放为 0 |
| `ref_clipped` / `mic_clipped` | int | 回采通道 / 麦克风通道幅度 ≥ 32000 的采样数，说明削顶 |
| `ack_ms` | int | 唤醒应答从开始播放到回采通道变响（峰值 ≥ 2000）的毫秒数，含一次读取的缓冲时长，是上限。只在这 10 秒内播过应答时才有 |

## 规则

- 设备只在 `session.started` 之后、`session.end` 之前上送音频。上送的是 AEC 之后的音频。
- 上行按实时节奏发送，不攒包，不突发。
- 后台下发的音频已重采样到 16 kHz。
- 下行按播放速度发送，最多领先设备播放约 200 ms。云端回复比实时快，多出的部分留在后台排队，设备不用缓冲整段回复。设备用约 1 秒的环形缓冲吸收网络抖动，攒到 100–200 ms 再开始播放。
- 打断时后台丢掉排队中的下行音频，设备冲刷自己的播放缓冲。
- 打断时设备本地先 flush，再发 `interrupt`。不等后台确认。
