# 小豆家用 AI 精灵

小豆是跑在你自己电脑上的本机 Agent 后台，外加一个只负责麦克风和扬声器的局域网语音入口。设备只做离线唤醒、采集、AEC 和播放。会话、工具和云端接入都在本机后台。云端用火山引擎：Seeduplex 负责听和说，方舟 `doubao-seed-2-1-pro-260915` 负责工具和专业推理。

完整技术方案：[《小豆家用 AI 精灵完整技术方案（2026-12-07）》](https://docs.google.com/document/d/1RfhyCsXwt9kwOnhxTiHs0tx5cw9o21nOx9wWFWlTjtk/edit)。本仓只记录实现层面的约定。

## 目录

```
.
├── docs/
│   ├── architecture.md      分层、模块边界、技术选型
│   ├── protocol.md          设备 ↔ 本机后台的局域网协议（唯一出处）
│   ├── poc.md               POC 步骤与验收标准
│   └── open-questions.md    待核实项
├── config/
│   └── xiaodou.example.yaml 本机配置模板；复制为 xiaodou.yaml 后填密钥
├── host/                    本机后台（Python，uv 管理）
│   ├── src/xiaodou_host/
│   │   ├── config.py        配置加载
│   │   ├── gateway/         设备网关：局域网 WebSocket，收上行 PCM，下发音频和控制
│   │   ├── session/         会话状态机：待机 / 会话中 / 结束中
│   │   ├── cloud/
│   │   │   ├── rtc/         路径 A（主路径）：StartVoiceChat 混合编排 + RTC 桥接客户端
│   │   │   └── realtime/    路径 B（备选）：Seeduplex Realtime WebSocket
│   │   ├── skills/          工具实现（纯函数），POC 只有天气
│   │   └── mcp/             把 skills 暴露为 MCP Server 的薄适配层
│   ├── rtc_bridge/          RTC 入房桥接进程（C++，火山 RTC macOS SDK，自定义音频进出）
│   ├── tools/
│   │   └── sim_device.py    用电脑耳麦模拟设备，按局域网协议接后台
│   └── tests/
└── firmware/                设备固件（ESP-IDF，ESP32-S3）
    ├── main/                入口与设备侧会话流程
    └── components/
        ├── audio_io/        I2S 采集（16 kHz / mono / int16）与播放、连续重采样
        ├── aec/             ESP-SR AEC（FD 模式）+ 播放参考音
        ├── wake/            按键开门、WakeNet / MultiNet 唤醒
        ├── playback/        播放缓冲与打断时冲刷（flush）
        └── lan_link/        到本机后台的 WebSocket 客户端
```

POC 不做的东西不建目录：降噪、波束成形、麦克风阵列、配置界面、密钥保险库、外壳、常开主机。

## POC 步骤与目录对应

| 步骤 | 内容 | 目录 |
| --- | --- | --- |
| 1 | 开通豆包语音、方舟、RTC 应用，密钥写入本机配置 | `config/` |
| 2 | 后台骨架：配置加载、会话状态机、天气 skill | `host/src/xiaodou_host/{config.py,session,skills}` |
| 3 | 打通混合编排会话，用电脑耳麦验证 | `host/src/xiaodou_host/cloud/rtc`、`host/rtc_bridge`、`host/tools/sim_device.py` |
| 4 | 设备音频闭环：采集、播放、局域网、AEC、flush | `firmware/components/{audio_io,aec,playback,lan_link}`、`host/src/xiaodou_host/gateway` |
| 5 | 开门方式：按键或 WakeNet，必要时 MultiNet「xiao dou xiao dou」 | `firmware/components/wake` |
| 6 | 打断联调 | `firmware/components/playback`、`host/src/xiaodou_host/session` |
| 7 | 按成功标准验收 | `docs/poc.md` |

## 快速开始（本机后台）

```sh
cp config/xiaodou.example.yaml config/xiaodou.yaml   # 填入密钥，chmod 600
cd host
uv sync
uv run pytest
uv run xiaodou-host --config ../config/xiaodou.yaml
```

固件需要 ESP-IDF v5.x 工具链：

```sh
cd firmware
idf.py set-target esp32s3
idf.py build
```

`config/xiaodou.yaml` 已在 `.gitignore` 中。密钥不进仓库，也不写进设备。
