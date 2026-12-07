# 架构

## 分层

| 层 | 职责 | 不做的事 |
| --- | --- | --- |
| 设备 | 离线唤醒或按键开门；16 kHz 单声道采集；AEC；上送处理后的音频；播放下行音频；打断时冲刷播放缓冲 | 不跑大模型，不连火山，不存 API Key |
| 局域网 | 设备与本机后台之间的音频和控制通道，见 [protocol.md](protocol.md) | 不把原始麦克风流直接送公网 |
| 本机后台 | 会话状态机、设备网关、云端连接、工具执行、配置加载 | 不做保险库、配置界面，不自研「谁来回答」的编排器 |
| 火山云 | Seeduplex 听和说；Seed-2.1-Pro 推理和工具决策 | 不做唤醒 |

## 本机后台模块

| 模块 | 目录 | 职责 |
| --- | --- | --- |
| 配置加载 | `config.py` | 读取 `config/xiaodou.yaml` |
| 设备网关 | `gateway/` | 接受设备 WebSocket 连接，收上行 PCM，下发音频和控制，把打断转给播放通路 |
| 会话状态机 | `session/` | 待机 → 会话中 → 结束中 → 待机；建连、空闲超时、异常重连、优雅关闭 |
| 云端连接器 | `cloud/` | `CloudSession` 接口，两种实现：`rtc`（主路径）和 `realtime`（备选） |
| 工具 | `skills/` | 纯函数实现；POC 只有天气 |
| MCP 适配 | `mcp/` | 把 `skills` 包成 MCP Server，供 `LLMConfig.MCP` 使用 |

工具以纯函数为中心。Function Calling（`LLMConfig.Tools`、Realtime 的 `session.tools`）和 MCP 都是薄适配层，调用同一份函数。

## 云端接入

**路径 A（主路径）：RTC 混合编排。** 后台调用 `StartVoiceChat`，`OutputMode = 1`，同时配置 `LLMConfig`（模型 `doubao-seed-2-1-pro-260915`）。每轮同时送给 Seeduplex 和 Pro；Pro 要调工具就用 Pro 的输出，否则用 Seeduplex 的输出。后台不自研这套选择逻辑。

**路径 B（备选）：Seeduplex Realtime WebSocket。** 后台直连 `wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue`，用 `session.tools` 声明工具，难题在工具实现里转调 Pro。

## 技术选型

**后台用 Python，RTC 入房用 C++ 桥接进程。**

火山 RTC 客户端 SDK 只有 Android、iOS、macOS（C++ / Objective-C）、Windows、Linux、Web、Electron 版本，没有 Python 版。Native SDK 支持自定义音频采集和渲染：`setAudioSourceType` 设为外部源，每 10 ms 调一次 `pushExternalAudioFrame`。后台要把设备音频推进 RTC 房间，再把下行音频拉出来，所以入房这一段必须用 Native SDK。

因此 `host/rtc_bridge/` 是一个小 C++ 进程，只做三件事：入房、推上行 PCM、拉下行 PCM。它和 Python 后台之间走本机 Unix socket。其余逻辑都在 Python 里：`StartVoiceChat` 等 OpenAPI 调用、状态机、网关、工具、MCP、路径 B。Python 适合这些工作，因为 WebSocket、音频、MCP SDK 都现成。

## 音频格式

| 段 | 格式 |
| --- | --- |
| 设备采集、AEC、上行 | PCM int16 小端，单声道，16 kHz，20 ms 一帧（640 字节） |
| 云端下行 | 24 kHz（Seeduplex 只支持这个输出采样率） |
| 后台 → 设备 | 后台连续重采样到 16 kHz 再下发，设备播放和 AEC 参考同为 16 kHz |

重采样必须跨帧连续，不能每帧独立从头转换，否则 AEC 参考音不连续。
