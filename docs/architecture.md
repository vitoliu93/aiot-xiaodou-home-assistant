# 架构

## 分层

| 层 | 职责 | 不做的事 |
| --- | --- | --- |
| 设备 | 离线唤醒或按键开门；16 kHz 单声道采集；AEC；上送处理后的音频；播放下行音频；打断时冲刷播放缓冲 | 不跑大模型，不连火山，不存 API Key |
| 局域网 | 设备与本机后台之间的音频和控制通道，见 [protocol.md](protocol.md) | 不把原始麦克风流直接送公网 |
| 本机后台 | 会话状态机、设备网关、云端会话、工具执行、配置加载 | 不做保险库、配置界面 |
| 火山云 | Seeduplex 听、说、决定何时转交请求；System One 判定请求难易；方舟模型当场回答简单请求 | 不做唤醒 |
| 执行者 | 无界面 Claude Code，在后台执行复杂任务（上网、读网页、写 Google Doc） | 不和用户直接对话 |

## 本机后台模块

| 模块 | 目录 | 职责 |
| --- | --- | --- |
| 配置加载 | `config.py` | 读取 `config/xiaodou.yaml`，再读 `credentials_file` 指向的共用凭证 |
| 设备网关 | `gateway/` | 接受设备 WebSocket 连接，收上行 PCM，下发音频和控制 |
| 会话 | `session/` | 状态机（待机 → 会话中 → 结束中 → 待机）；每条设备连接一个 `DeviceSession`，桥接音频、判空闲超时 |
| 云端会话 | `cloud/` | `CloudSession` 接口；`realtime` 是 Seeduplex WebSocket，`fake` 是本地回环 |
| 音频 | `audio/` | 24 kHz → 16 kHz 连续重采样 |
| 工具 | `skills/` | 纯函数实现，统一经 `skills.call` 调用。供快答模型使用，不直接挂给 Seeduplex |
| 任务 | `tasks/` | 前台工具（`frontdesk.py`）、难易判定（`router.py`）、快答（`quick.py`）、任务库（`store.py`）、执行调度（`runner.py`） |

## 云端接入：Seeduplex Realtime WebSocket

后台直连 `wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue`，请求头 `X-Api-Key` 用豆包语音新版控制台的 API Key。一个设备会话对应一条 WebSocket。

| 事件 | 方向 | 用途 |
| --- | --- | --- |
| `session.create` / `session.created` | 上 / 下 | 建会话。模型固定 `1.2.6.1`；输入 `pcm` 16 kHz；输出 `pcm_s16le` 24 kHz；带 `instructions`、`voice`、`tools` |
| `input_audio_buffer.append` | 上 | 上行音频，Base64 放在 `audio` 字段，20 ms 一包，按实时节奏发送 |
| `response.output_audio.delta` | 下 | 下行音频，Base64 放在 `delta` 字段 |
| `conversation.item.input_audio_transcription.started` | 下 | 识别到用户开口。模型正在说话时收到它，视为用户插话，通知设备冲刷播放缓冲 |
| `response.cancel` | 上 | 设备侧判定打断时，取消正在进行的回复 |
| `response.function_call_arguments.done` | 下 | 工具调用，`items[]` 带 `call_id`、`name`、`arguments` |
| `conversation.item.create` | 上 | 回传工具结果：`role: tool`、相同 `call_id`、`content: [{type: input_text, text}]` |
| `session.close` / `session.closed` | 上 / 下 | 关会话。必须等到 `session.closed` 再断开，否则报 `ContextCanceled` |

`session.tools` 用扁平格式：`{"type": "function", "name", "description", "parameters"}`。嵌套在 `function` 下的写法会被忽略，模型不会调工具。

## 前台与后台

小豆是前台：负责对话和接收请求，不自己干活。Seeduplex 只挂两个工具：

| 工具 | 用途 |
| --- | --- |
| `handle_request` | 用户提出任何问题或要求时调用，传入补全指代后的原话 |
| `list_tasks` | 用户问任务进度时调用，返回最近 5 个任务的状态和结果 |

`handle_request` 先用方舟 System One（beta，`POST /api/v1/systemone`，模型 `doubao-seed-2-1-lite-260915`，请求头 `ark-beta-systemone-api: true`）出一道多选一题：`simple`（几秒内能答完）或 `complex`（多步操作、浏览多个网页、写文档）。判定约 0.3–0.9 秒。`simple` 的概率低于 `tasks.route_threshold`（默认 0.7）或判定出错时，按 `complex` 处理。

| 判定 | 处理 | 返回给 Seeduplex |
| --- | --- | --- |
| `simple` | 方舟 Chat 模型（`ark.model`，关深度思考）调用一次，带 `skills/` 里的工具。它直接作答，或选工具并抽参数；工具结果不再回给方舟 | `{type: answer, answer}` 或 `{type: data, data}`，Seeduplex 念答案或用口语说出数据要点 |
| `complex` | 写进任务库，交给执行者 | `{type: task, task_id}`，Seeduplex 告诉用户已记下 |

System One 只做判定，不生成文字，也不抽参数。参数抽取和工具调用都在快答模型里做。

## 后台任务

任务库是 SQLite，默认在 `~/.local/share/xiaodou/tasks.db`（`tasks.data_dir` 可改）。状态：排队中 → 进行中 → 已完成或失败。后台重启时，进行中的任务记为失败。

调度器按 `tasks.max_parallel`（默认 1）取排队的任务，每个任务在 `work/<任务号>/` 下起一个执行者：

```
claude -p --output-format stream-json --verbose --dangerously-skip-permissions <提示词>
```

执行者权限全开，用本机 Claude Code 的 MCP 连接（Google Docs、Google Drive）。流式输出写进 `work/<任务号>/stream.jsonl`。最后的 `result` 事件给出结果：提示词要求它最后写不超过 80 字的口语摘要，有链接时另起一行写 `LINK: <链接>`。超过 `tasks.timeout_min`（默认 60）分钟记为失败。`tasks.claude_model` 指定执行者的模型，默认 `sonnet`。

## 对话磁带

小豆只有一条磁带：`tasks.db` 的 `tape` 表（`tape.py`），所有会话、所有请求都往同一条上追加。表上有触发器，更新和删除都会报错。磁带放在 `tasks.db` 而不是 `telemetry.db`：它是业务数据，要读回给模型；`telemetry.db` 是诊断日志。

每条记录有时间、设备会话号、种类、文字和附加数据。种类：

| 种类 | 谁写 | 内容 |
| --- | --- | --- |
| `user` | Seeduplex | 用户说的每句话（云端转写），闲聊也记 |
| `assistant` | Seeduplex | 小豆的回复文字 |
| `announce` | Seeduplex | 播完的任务播报；被打断的不记 |
| `request` | 前台 | `handle_request` 收到的请求 |
| `route` | 前台 | 难易判定和置信度 |
| `tool` | 前台 | 快答调用的工具名和结果 |
| `answer` | 前台 | 快答直接给出的答案 |
| `task.submitted` / `task.finished` | 前台 | 任务号、请求；做完的摘要或失败原因 |
| `anchor` | 前台 | 锚点：之前记录的摘要，`data.upto` 是它覆盖到的最后一条 |

**后台（`handle_request`）的上下文** 从磁带组装：取最后一个锚点的摘要，加上它覆盖范围之后的记录，转成方舟的 messages，放在当前请求前面。条数和字数有上限（`tape.context_entries` 默认 40 条，`tape.context_chars` 默认 4000 字，单条截到 300 字），超出时只带最新的那些，同时在请求之外异步调方舟写一个新锚点：把除最新 `tape.keep_recent`（默认 10）条以外的记录压成 300 字以内的摘要。摘要失败或还没写好时，退化成只带最新的若干条，不拖慢当次回答。交给执行者的任务也带上最近 10 条记录，写在 `claude -p` 的提示词里，帮它理解「刚才那个」；执行者仍然是一个任务一个进程。

**前台语音模型** 不读整条磁带。开会话时把最近 `tape.front_turns`（默认 5）轮对话（`user` 配上它后面的 `assistant` / `announce`）写进 `instructions`。关于用户的事实留了接口 `Tape.user_facts()`，现在返回空。

Seeduplex 文档里的两种历史注入实测都不起作用：`session.create` 的 `extension.dialog.dialog_context`（试过秒和毫秒时间戳，也试过放在 `session.dialog` 下），以及 `conversation.item.create` 的 `type: message` 条目（服务端回 `conversation.item.added`，但模型仍说「你没跟我说过」）。写进 `instructions` 实测有效，所以用它。

**时效。** 前台和后台的提示词都写明：天气、新闻、时间、价格这类会变的事，历史里的答案已经过时，要重新查。后台把这句话放在历史之后、当前请求之前；放在开头时，实测模型会照搬半分钟前查到的天气。

## 结果播报

任务结束后，后台用 `speech_text_buffer.commit` 让 Seeduplex 念一句播报，格式是「你之前让我做的「<请求>」完成了。<摘要>」。

- 任务结束时有会话：等模型说完、用户说完后 1.5 秒再播，最多等 60 秒。
- 没有会话，或 60 秒内没轮到：留在任务库里，下次会话开始时先播。

播过的任务记为已播，不再重复。

## 会话日志与遥测

后台把每次会话记成结构化事件，用来观察和迭代。所有数据只在本机，不接外部服务。

| 存储 | 位置 |
| --- | --- |
| 事件库 | `<data_dir>/telemetry.db`（SQLite，`sessions` 和 `events` 两张表） |
| 录音 | `<data_dir>/sessions/<日期>/<会话号>/up.wav`（设备上送，AEC 后）和 `down.wav`（下发播放）。两个文件按会话开始后的实际时间对齐，空隙补静音。保留 `telemetry.retention_days` 天（默认 30），后台每天清理 |

`data_dir` 默认 `~/.local/share/xiaodou`。各模块调用 `telemetry.emit(kind, **data)` 写事件；会话号来自 `DeviceSession` 设置的上下文变量，云端会话和工具调用里发出的事件自动带上它。

| 事件 | 来源 | 用途 |
| --- | --- | --- |
| `session.start` / `session.end` | 会话 | 触发方式、设备是否播了唤醒应答（`ack`）、结束原因、时长 |
| `user.speech_start` / `user.text` | Seeduplex | 用户开口、识别文本 |
| `assistant.audio_start` / `audio_done` / `canceled` / `text` | Seeduplex | 小豆出声时刻、回复文本。每轮时延 = `user.text` 到下一个 `assistant.audio_start` |
| `tool.call` / `tool.result` | Seeduplex | 工具名、参数、耗时、结果 |
| `route` / `quick` | 前台 | System One 判定结果、置信度、耗时；快答耗时 |
| `task.submitted` / `started` / `finished` | 前台、调度器 | 任务时长、执行轮数、费用（美元）、链接或错误 |
| `announce` | Seeduplex | 播报内容、是否完整播完 |
| `push.request` | 前台 | 任务做完时没有会话，请待机的设备开会话（`session.start` 的触发方式是 `push`） |
| `task.list` | 前台 | `list_tasks` 的关键词和返回的任务号 |
| `task.acknowledged` | 前台 | 用户表示知道了的任务号，之后不再播报 |
| `display.text` | 会话 | 下发给设备屏幕的文字字数和角色：`assistant` 回复、`user` 用户的话、`thinking` 等待中的「…」（`reply.text`） |
| `tape.context` / `tape.anchor` | 前台 | 后台这次带了多少条磁带记录、从哪个锚点起、有没有截掉；新锚点覆盖到哪条、摘要字数、耗时、失败原因 |
| `thinking.start` / `thinking.say` / `thinking.end` | Seeduplex | 前台调用工具到开始出声回答之间的等待：开始时的工具名；说「我想一下」时已等了多久；结束原因（`answer`、`interrupt`、`closed`）、总时长、说没说、是否转成了后台任务 |
| `interrupt` | 会话 | 打断来源：`device` 或 `cloud` |
| `usage` | Seeduplex、System One、快答 | token 用量 |
| `cloud.error` | Seeduplex | 云端错误 |
| `device.hello` / `device.telemetry` | 设备 | 固件版本、重启原因、信号、内存、播放欠载、回采和麦克风电平、唤醒应答出声时延等，字段见 [protocol.md](protocol.md) |
| `device.volume` | 网关 | 设备连上后下发的喇叭音量 |

查看用 `xiaodou-logs`（在 `host/` 下 `uv run xiaodou-logs`）：不带参数列最近会话；`show <会话号前缀>` 按时间线显示一次会话、每轮时延和录音路径；`stats --days N` 按天统计时延、判定分布、任务费用、token 和设备计数。

## 打断

打断有两个来源，处理相同：设备立即冲刷播放缓冲，后台丢掉队列里没发出去的下行音频。

- 设备侧判定（本地 VAD 或按键）：设备先 flush，再发 `interrupt`；后台收到后发 `response.cancel`。
- 云端判定：后台在模型说话时收到 `transcription.started`，向设备发 `interrupt`。

云端下发音频比实时快，一段回复常在几秒内全部到达，设备还要播很久。所以「模型在说话」按设备的预计播完时刻判断：每转发一块音频就累加它的时长，打断时清零。打断后，旧回复（同一 `response_id`）晚到的音频直接丢弃。空闲计时也从预计播完时刻算起。

## 会话结束

无人说话超时由后台判断：`session.idle_timeout_s` 内没有有声的下行音频（峰值低于 `VOICE_PEAK` 算静音），就关闭会话。关闭时先发 `session.close`。

## 音频格式

| 段 | 格式 |
| --- | --- |
| 设备采集、AEC、上行 | PCM int16 小端，单声道，16 kHz，20 ms 一帧（640 字节） |
| 云端下行 | `pcm_s16le` 24 kHz（Seeduplex 只支持这个采样率） |
| 后台 → 设备 | 后台连续重采样到 16 kHz 再下发，设备播放和 AEC 参考同为 16 kHz |

重采样器保留滤波历史和相位，分块处理和整段处理结果一致（`tests/test_resample.py` 验证）。

## 为什么不用 RTC 混合编排

立项方案的主路径是 RTC `StartVoiceChat` 混合编排。没有采用，原因有两条：

- `StartVoiceChat` 的 Seeduplex 配置，文档只写了旧版控制台的 APP ID + Access Token，没写支持新版 API Key（未实测）。
- 直连 WebSocket 不需要 RTC 房间、C++ 入房进程和 RTC 计费，链路更短。Seeduplex 3.0 自己支持工具调用，前台转交请求、后台判定和执行的分工照样成立。

## 技术选型

后台用 Python，uv 管理。WebSocket、HTTP、音频处理都有现成库，单进程即可。
