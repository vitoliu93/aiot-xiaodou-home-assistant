# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目定位

小豆是跑在用户电脑上的本机 Agent 后台，加一个只管麦克风和扬声器的 ESP32-S3 局域网语音设备。设备不连云、不存密钥；会话、工具和云端接入都在本机后台。云端只用火山引擎：Seeduplex（豆包实时语音 3.0）负责听和说，方舟 `doubao-seed-2-1-pro-260915` 负责工具和推理。不要用 `doubao-seed-2-0-pro-260215`（2027-01-22 下线）。

完整方案在 README 链接的 Google 文档。当前阶段是 POC，范围和验收标准见 `docs/poc.md`。POC 明确不做：降噪、波束成形、麦克风阵列、配置界面、密钥保险库、外壳、常开主机。不要顺手加这些。

## 常用命令

本机后台（在 `host/` 下执行）：

```sh
uv sync                                   # 安装依赖
uv run pytest                             # 全部测试
uv run pytest tests/test_session.py::test_full_cycle   # 单个测试
uv run xiaodou-host --config ../config/xiaodou.yaml    # 启动，设备网关监听 ws://0.0.0.0:8765/device
uv run --extra sim python tools/sim_device.py          # 用电脑耳麦模拟设备（需戴耳机，没有 AEC）
```

RTC 桥接进程：`cmake -S host/rtc_bridge -B host/rtc_bridge/build && cmake --build host/rtc_bridge/build`。火山 RTC SDK 放在 `host/rtc_bridge/third_party/`，不进仓库。

固件（需要 ESP-IDF v5.x，在 `firmware/` 下）：`idf.py set-target esp32s3 && idf.py build`。

本机配置：复制 `config/xiaodou.example.yaml` 为 `config/xiaodou.yaml`（已被忽略）。`config.py` 只解析 `gateway`、`session`、`cloud` 三段，其余各段原样放进 `Config.secrets`。

## 架构要点

**三个进程，两种语言。** Python 后台是中枢。C++ `rtc_bridge` 只做 RTC 入房和音频进出，因为火山 RTC 只有 Native/Web SDK，没有 Python 版。两者走本机 Unix socket（路径在 `rtc.bridge_socket`）。固件是第三个进程，经局域网 WebSocket 连后台。

**云端两条路径，共用 `cloud/base.py` 的 `CloudSession` 接口。**
- `cloud/rtc`（主路径）：调 `StartVoiceChat`，`OutputMode = 1` + `LLMConfig` 混合编排。每轮同时送 Seeduplex 和 Pro，由火山根据「Pro 是否调工具」选输出。后台不自研这套选择逻辑。
- `cloud/realtime`（备选）：直连 Seeduplex Realtime WebSocket，工具走 `session.tools`，难题在工具实现里转调 Pro。
- 配置项 `cloud.path` 选路径。

**工具以纯函数为中心。** `skills/` 里每个工具注册到 `REGISTRY`（名称、描述、JSON Schema 参数、async 函数）。Function Calling 和 `mcp/` 都只是读 `REGISTRY` 的薄适配层。新增 skill 用同一种注册方式，不另做框架。

**局域网协议只写在 `docs/protocol.md`。** 后台 `gateway/protocol.py` 和固件 `lan_link` 都按它实现，改协议先改文档，再同步两端和 `tests/test_protocol.py`。

**会话状态机** 在 `session/state.py`：IDLE → ACTIVE → CLOSING → IDLE，转移表是唯一合法路径，非法事件抛 `ValueError`。

## 音频硬约束

- 上行（设备采集 → AEC → 后台 → 云端）：PCM int16 小端、单声道、16 kHz、20 ms 一帧（640 字节），按实时节奏发送，不攒包。
- 云端下行固定 24 kHz。后台重采样到 16 kHz 再下发设备。重采样必须跨帧连续，否则 AEC 参考音断裂。
- AEC 在设备上做（ESP-SR `AEC_MODE_FD_LOW_COST`），参考音取实际送进喇叭的 PCM。AEC 是 POC 必做项，不能为了省事退回半双工。
- 打断时设备先本地 `playback_flush()`，再发 `interrupt`，不等后台确认。
- 暂停送麦时必须按 Seeduplex 文档发静音事件保活；Realtime 路径关会话先发 `session.close` 再断开。

## 文档约定

`docs/open-questions.md` 记录尚未核实的接口细节（工具调用回传通道、空闲超时字段名、`LLMConfig.MCP` 可达性等）。实现到相关模块前先查火山官方文档确认，不臆造字段名；确认后把结论写进对应文档并删掉该条。
