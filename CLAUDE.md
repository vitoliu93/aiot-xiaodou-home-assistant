# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目定位

小豆是跑在用户电脑上的本机 Agent 后台，加一个只管麦克风和扬声器的 ESP32-S3 局域网语音设备。设备不连云、不存密钥；会话、工具和云端接入都在本机后台。小豆是前台：Seeduplex（豆包实时语音 3.0）负责听、说，把用户的请求经工具 `handle_request` 转交后台。后台用方舟 System One 判定难易：简单的由方舟 `deepseek-v4-1-flash-economy-261017`（`config/xiaodou.yaml` 的 `ark.model`，关深度思考 `reasoning_effort: none`）带工具当场答；复杂的写进任务库，由无界面 Claude Code（`claude -p`，权限全开）执行，完成后用语音播报。执行者在哪个目录启动，由方舟文本模型按 `tasks.workdirs` 表、记忆里的偏好和任务原文选（`tasks/workdirs.py`），都不合适时用 `work/<任务号>/`；产物一律放 `work/<任务号>/`。后台直连 Seeduplex WebSocket，不用 RTC。细节见 `docs/architecture.md`「前台与后台」。

完整方案在 README 链接的 Google 文档。当前阶段是 POC，范围和验收标准见 `docs/poc.md`。POC 明确不做：降噪、波束成形、麦克风阵列、配置界面、密钥保险库、外壳、常开主机。不要顺手加这些。

## 常用命令

本机后台（在 `host/` 下执行）：

```sh
uv sync                                   # 安装依赖
uv run pytest                             # 全部离线测试（默认跳过 live 标记）
uv run pytest -m live                     # 联网测试（天气接口）
uv run pytest tests/test_session.py::test_full_cycle   # 单个测试
uv run xiaodou-host --config ../config/xiaodou.yaml    # 启动，设备网关监听 ws://0.0.0.0:8765/device；日志同时写 ../logs/xiaodou-host.log（含对话文本和工具调用）
uv run --extra sim python tools/sim_device.py          # 用电脑耳麦模拟设备（需戴耳机，没有 AEC）；回车=打断
uv run python tools/sim_device.py --silent             # 不开音频设备，只验证连通
uv run python tools/verify_cloud.py                    # 用最便宜的调用检查方舟和 Seeduplex 凭证
uv run python tools/converse_file.py "北京今天天气怎么样" -v   # 合成语音和真实云端对话一轮（会产生少量费用）；--barge 测打断
uv run python tools/make_prompts.py                     # 用云端音色重新合成唤醒应答「诶？」和「我想一下」（会产生少量费用）
uv run xiaodou-logs                                    # 最近会话；show <会话号> 看时间线和录音；stats 看每天时延、费用、设备计数
uv run xiaodou-memory list --all                       # 用户记忆；dream --dry-run 试跑提炼；mark-test 把外放测试会话排除出提炼
uv run xiaodou-memory terms list --all                 # 术语表；terms add "<正确写法>" --wrong "<错写>" --note "<说明>"
```

固件（需要 ESP-IDF v5.x，在 `firmware/` 下）：`idf.py set-target esp32s3 && idf.py build`。换 Wi-Fi 不用重编：插 USB 后 `uv run --with pyserial firmware/tools/wifi.py add "<ssid>" "<password>"`（板子只支持 2.4 GHz）。

本机配置：复制 `config/xiaodou.example.yaml` 为 `config/xiaodou.yaml`（已被忽略）。密钥不在项目里，统一放在 `~/.config/volcengine/credentials.yaml`（多项目共用，权限 600），由 `credentials_file` 引用。`config.py` 解析 `gateway`、`session`、`cloud` 三段，其余设置进 `Config.settings`，凭证进 `Config.credentials`。

## 架构要点

**两个进程。** Python 后台是中枢；固件经局域网 WebSocket 连后台。后台对每个设备会话开一条到 Seeduplex 的 WebSocket。

**云端会话** 实现 `cloud/base.py` 的 `CloudSession` 接口，`cloud.path` 选实现：
- `cloud/realtime/session.py`：Seeduplex Realtime WebSocket，事件表见 `docs/architecture.md`。下行 24 kHz 经 `audio/resample.py` 连续重采样到 16 kHz。
- `cloud/fake.py`：本地回环，不连云，用于联调设备和测试。
- `session.tools` 必须用扁平格式 `{"type": "function", "name", "description", "parameters"}`；嵌套在 `function` 下会被静默忽略（实测）。
- 工具调用：收到 `response.function_call_arguments.done` 后执行 skill，用 `conversation.item.create`（`role: tool`，同一 `call_id`）回传。
- 云端打断：模型说话时收到 `transcription.started` 即视为用户插话，向设备发 `interrupt`。
- 关会话先发 `session.close`，等 `session.closed` 再断开。

**工具以纯函数为中心。** `skills/` 里每个工具注册到 `REGISTRY`（名称、描述、JSON Schema 参数、async 函数），统一经 `skills.call(name, arguments_json)` 调用，异常转成 `{"error": ...}` 回给模型。工具结果要短，会被模型念出来。新增 skill 用同一种注册方式，不另做框架。skill 只给快答模型（`tasks/quick.py`）用；Seeduplex 只挂 `tasks/frontdesk.py` 的 `handle_request`、`list_tasks` 和 `acknowledge_task`。

**对话磁带。** `tape.py` 是一条只追加的磁带（`tasks.db` 的 `tape` 表），记录用户和小豆说的话、后台的请求、判定、工具、答案和任务。后台 `handle_request` 从磁带取最后一个锚点之后的记录当上下文；前台开会话时只带最近几轮，写进 `instructions`。见 `docs/architecture.md`「对话磁带」。

**用户记忆。** `memory.py`：后台在空闲时用方舟模型从磁带提炼关于这家人的事实（`tasks.db` 的 `facts` 表，只追加版本，停用不删除），前台开会话时带上，总长有上限。用户说「记住」「忘掉」「不对，应该是…」走 `handle_request`：System One 照常判定，判为简单的由快答模型调记忆工具（`remember`、`correct`、`forget`、`recall`），提醒类判为复杂，进任务库。命令行 `xiaodou-memory revise` / `merge` 更正和合并，旧版本都留着。外放合成语音做测试后，用 `uv run xiaodou-memory mark-test` 把那几次会话标成测试，否则测试的话会被当成这家人的事。见 `docs/architecture.md`「用户记忆」。

**术语表。** `glossary.py`：用户纠正过的名字和词的写法（`tasks.db` 的 `glossary` 表，只追加版本）。用户说「不是张山，是张珊」时，快答模型调 `spelling` 工具写入。后台收到请求先用代码替换错写，磁带留原文；前台开会话时术语单独一段写进 instructions（`glossary.front_chars`，不占事实额度）。见 `docs/architecture.md`「术语表」。

**会话日志与遥测。** 各模块用 `telemetry.emit(kind, **data)` 写结构化事件到 `<data_dir>/telemetry.db`，会话录音在 `<data_dir>/sessions/`，见 `docs/architecture.md`「会话日志与遥测」。新增功能要同时加事件，否则线上看不到它的表现。

**局域网协议只写在 `docs/protocol.md`。** 后台 `gateway/protocol.py` 和固件 `lan_link` 都按它实现，改协议先改文档，再同步两端和 `tests/test_protocol.py`。

**会话** 分两层：`session/state.py` 是转移表（IDLE → ACTIVE → CLOSING → IDLE，非法事件抛 `ValueError`）；`session/controller.py` 的 `DeviceSession` 每条设备连接一个，驱动状态机、桥接上下行音频、判空闲超时：双方都没声音（没有有声下行音频，峰值阈值 `VOICE_PEAK`；没有新的用户识别事件；没有工具在跑）满 `session.idle_timeout_s` 才关；小豆满 `session.max_listen_s` 没出声时，不管云端是否还听到声音都关。

## 音频硬约束

- 上行（设备采集 → AEC → 后台 → 云端）：PCM int16 小端、单声道、16 kHz、20 ms 一帧（640 字节），按实时节奏发送，不攒包。
- 云端下行固定 24 kHz。后台重采样到 16 kHz 再下发设备。重采样必须跨帧连续，否则 AEC 参考音断裂。
- AEC 在设备上做（ESP-SR `AEC_MODE_FD_LOW_COST`），参考音取实际送进喇叭的 PCM。AEC 是 POC 必做项，不能为了省事退回半双工。
- 打断时设备先本地 `playback_flush()`，再发 `interrupt`，不等后台确认。
- 暂停送麦时必须按 Seeduplex 文档发静音事件保活；Realtime 路径关会话先发 `session.close` 再断开。

## 文档约定

`docs/open-questions.md` 记录尚未核实的接口细节。实现到相关模块前先查火山官方文档确认，不臆造字段名；确认后把结论写进对应文档并删掉该条。
