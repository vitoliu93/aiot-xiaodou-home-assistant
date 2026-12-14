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
| 任务 | `tasks/` | 前台工具（`frontdesk.py`）、难易判定（`router.py`）、快答（`quick.py`）、任务库（`store.py`）、执行调度（`runner.py`）、选工作目录（`workdirs.py`） |

## 云端接入：Seeduplex Realtime WebSocket

后台直连 `wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue`，请求头 `X-Api-Key` 用豆包语音新版控制台的 API Key。一个设备会话对应一条 WebSocket。

| 事件 | 方向 | 用途 |
| --- | --- | --- |
| `session.create` / `session.created` | 上 / 下 | 建会话。模型固定 `1.2.6.1`；输入 `pcm` 16 kHz；输出 `pcm_s16le` 24 kHz；带 `instructions`、`voice`、`tools` |
| `input_audio_buffer.append` | 上 | 上行音频，Base64 放在 `audio` 字段，20 ms 一包，按实时节奏发送 |
| `response.output_audio.delta` | 下 | 下行音频，Base64 放在 `delta` 字段 |
| `conversation.item.input_audio_transcription.started` | 下 | 识别到用户开口。模型正在说话时收到它，视为用户插话，通知设备冲刷播放缓冲 |
| `conversation.item.input_audio_transcription.delta` / `.completed` / `.failed` | 下 | 识别中的增量文本 / 模型判定用户说完 / 识别失败。会话空闲计时用它们判断用户是否还在说 |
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

调度器按 `tasks.max_parallel`（默认 3）取排队的任务，每个任务起一个执行者，多个任务同时做。同时做完的任务按完成顺序逐条播报（云端会话的播报锁保证不叠在一起）：

```
claude -p --output-format stream-json --verbose --dangerously-skip-permissions <提示词>
```

执行者权限全开，用本机 Claude Code 的 MCP 连接（Google Docs、Google Drive）。流式输出写进 `work/<任务号>/stream.jsonl`。最后的 `result` 事件给出结果：提示词要求它最后写不超过 80 字的口语摘要，有链接时另起一行写 `LINK: <链接>`。超过 `tasks.timeout_min`（默认 60）分钟记为失败。`tasks.claude_model` 指定执行者的模型，默认 `sonnet`。

**工作目录。** 用户的各类事务在不同目录下有各自的规则（`AGENTS.md`）和 skill。`tasks.workdirs` 是一张表，每行一个路径和一句「什么事去这里做」。任务进任务库时，后台（`tasks/workdirs.py`）调方舟文本模型（`ark.model`），给它这张表、记忆里的全部生效事实和任务原文，让它选一个目录或选「都不合适」，不用关键词匹配。结果存进任务记录的 `workdir` 和 `workdir_why` 两列。执行者在选中的目录里启动，Claude Code 自动加载那里的规则和 skill（在一个只有 `AGENTS.md`、没有 `CLAUDE.md` 的目录里用同样参数实测，执行者不读文件就答出了 `AGENTS.md` 里写的步骤）。表为空、模型选「都不合适」或出错、选中的路径不存在时，在默认目录 `work/<任务号>/` 里做；路径不存在另记 `task.workdir_missing`。选择在任务入库时异步进行，不拖慢 `handle_request` 的回答；执行者启动前等它选完。

用户可以用嘴纠正目录：「这个应该去电脑维护那个目录做」「以后这类事去公司那个目录」由 System One 判为简单，快答模型调 `remember` 记成「<哪类事>去<目录>做」；同一类事已有偏好时调 `correct` 改那条。下次选目录时，模型照记忆里的偏好选。新增目录只能改配置。

**产物。** 不管在哪个目录做，每个任务都有自己的产物目录 `work/<任务号>/`，`stream.jsonl` 也写在这里。在用户目录里做时，提示词要求执行者不在当前目录留临时文件：临时文件和交给用户的产物放产物目录，只有当前目录的规则要求写在那里的内容（例如它规定的记录文件）才写在当前目录。

**无人值守的边界。** 执行者权限全开，用户目录里有会对外发消息、发布、改线上数据的 skill。提示词要求：对外发送（发消息、发邮件、投递、发布、推送）、删除、修改线上数据这类做了撤不回的事，除非用户原话明确要求，否则不做；把要发的内容准备好放进产物目录，在结果里说清下一步要用户做什么。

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

**前台语音模型** 不读整条磁带。开会话时把最近 `tape.front_turns`（默认 5）轮对话（`user` 配上它后面的 `assistant` / `announce`）写进 `instructions`。关于这家人的事实也一起写进去，见下一节「用户记忆」。

Seeduplex 文档里的两种历史注入实测都不起作用：`session.create` 的 `extension.dialog.dialog_context`（试过秒和毫秒时间戳，也试过放在 `session.dialog` 下），以及 `conversation.item.create` 的 `type: message` 条目（服务端回 `conversation.item.added`，但模型仍说「你没跟我说过」）。写进 `instructions` 实测有效，所以用它。

**时效。** 前台和后台的提示词都写明：天气、新闻、时间、价格这类会变的事，历史里的答案已经过时，要重新查。后台把这句话放在历史之后、当前请求之前；放在开头时，实测模型会照搬半分钟前查到的天气。

## 用户记忆

小豆从对话里记下关于这家人的长期事实，开会话时带给前台，越用越懂这家人。做法参照 Hermes Agent 的记忆和 OpenClaw 的 dreaming（「提炼」），但只取其中几样：小而硬的容量上限、会话内冻结的快照、后台复盘、晋升门槛、改写前留旧版本。代码在 `memory.py`。

**存储。** 事实放在 `tasks.db` 的 `facts` 表，不放磁带表，也不碰磁带的触发器。每次新增、改写、停用、恢复都插一行新版本，表上有触发器禁止更新和删除，所以旧版本和停用的事实都在，能查能恢复。一条事实的当前状态是它最新的那一行。每行记下依据：磁带记录号（`sources`）和这些记录的日期（`dates`，代码按磁带时间算，不用模型给的日期）。`memory_state` 表记提炼游标（处理到的磁带记录号）；`memory_test_sessions` 表记被标成测试的会话。

**三种事实和生效门槛。**

| 种类 | 来源 | 生效 |
| --- | --- | --- |
| `explicit` | 用户明说「记住」「以后」「总是」，`handle_request` 当场调工具 `remember` 写入 | 立即生效 |
| `stated` | 用户直接说出的稳定事实：称呼、家庭成员、住哪、忌口、明确的喜恶。提炼时加入 | 立即生效 |
| `habit` | 从反复的行为归纳的习惯，例如常问某个城市的天气。提炼时加入 | 先做候选，依据覆盖 2 个不同日期才生效 |

设备分不清谁在说话，家人和孩子都会用，所以事实按「这家人」记，主语写清楚（例如「家里养了一只猫」），不猜是谁说的。

**提炼。** 后台用方舟文本模型（默认同 `ark.model`，`memory.model` 可改）提炼，不占前台会话。触发时机：后台启动时补跑一次；之后在没有会话、离最后一条磁带记录和上次提炼都满 `memory.idle_min`（默认 10）分钟、且游标之后有新记录时再跑；提炼失败时，等下一个空闲期再试。输入是游标之后的 `user`、`assistant`、`announce` 记录，一次最多 `memory.batch_entries`（默认 200）条，不含锚点（锚点是模型写的摘要，不是用户的话）和测试会话；含敏感内容的行整行略去。模型只返回 JSON 操作（`add`、`revise`、`support`、`retire`、`merge`），由代码检查后执行：

- 每条操作的依据只能是这一批里用户说的话（`user` 记录）。没有依据的丢弃。`merge` 例外：它把几条生效事实合成一条，保留原来的依据，用在总长超出上限或条目重复时。
- 新增和改写的文字过一遍敏感内容过滤（见下）。
- `support` 给已有候选补依据，日期够 2 个时转为生效。提示词里列出已有候选，所以跨天的依据能接上。
- 一次停用的生效事实（含被合并掉的）超过四分之一，整次作废：游标不动，记 `memory.dream.rejected`。等磁带有新记录时重新提炼这一批。
- 全部操作和游标在一个事务里提交。

更正和合并不论来自语音、命令行还是提炼，都是给原条目加一个新版本：改写记 `revise`，合并时第一条记 `revise`（备注「合并了 …」），其余记 `retire`（备注「合并进 …」），都过敏感内容过滤，都发 `memory.fact` 事件。

提示词按 Hermes 后台复盘的规则写：只记对话里有依据的事；不从话题、语气推断性格、情绪、能力；一次性的请求不算长期偏好，除非用户说了「总是」「以后」「记住」；问某地天气不等于住在那里。

**使用。** 前台开会话时取一次生效的事实，写进 `instructions` 的「关于这家人」，会话内不变；新写入的事实下次开会话起生效。总长上限 `memory.front_chars`（默认 600 字）。放不下的事实整条不带，不截半句，`explicit` 优先；超出时下次提炼的提示词会要求合并精简。后台 `handle_request` 的快答和交给执行者的任务带同一份事实，快答那份带编号，供 `forget` 用。**事实会随 `instructions` 发给云端的 Seeduplex 语音模型，也会随请求发给方舟模型，这是既定设计。**

**语音控制。** 用户说「记住……」「忘掉……」、问「你记得我什么」，前台照常调 `handle_request`，后台照常用 System One 判定。判定标准里写明：记住或忘掉关于这家人的事、问记得什么算简单；设提醒、闹钟、日程、待办算复杂。简单的交给快答模型，它除了天气等工具，还有四个记忆工具：`remember`（写入 `explicit` 事实，说明里写了提醒和待办不算）、`correct`（用户说「不对，猫是三岁」「把不吃香菜改成不吃葱」时按编号改写原条目，旧版本留在历史里；找不到对应条目时什么也不改，告诉用户没记过）、`forget`（按编号停用，不删除）、`recall`（列出生效事实）。所以「记住明天九点提醒我买牛奶」照旧进任务库，不写事实。不给 Seeduplex 加新工具。

**不记的内容。** 密码、验证码、证件号、银行卡号、Wi-Fi 密码、电话号码。代码在每次写入前再过滤一遍（`memory.sensitive()`：关键词，加上连续 6 位以上的数字），不只靠提示词；被拦下的记 `memory.filtered`。

**测试会话。** 外放合成语音的测试和真人的话在磁带里分不开。做外放测试后，用 `xiaodou-memory mark-test` 把那几次会话标成测试，它们不参与提炼：

```sh
uv run xiaodou-memory mark-test 9a7a7330                     # 会话号前缀
uv run xiaodou-memory mark-test --from "2026-12-12 17:39" --to "2026-12-12 18:05"   # 按时间段
```

**命令行**（在 `host/` 下）：

```sh
uv run xiaodou-memory list [--all]        # 生效的事实；--all 加上候选和停用的
uv run xiaodou-memory history <编号>      # 一条事实的全部版本
uv run xiaodou-memory dream --dry-run     # 对真实磁带试跑一次提炼，只打印，不写入（只读打开数据库）
uv run xiaodou-memory dream               # 真跑一次
uv run xiaodou-memory remember "<事实>"   # 直接写一条 explicit 事实
uv run xiaodou-memory retire <编号>       # 停用；restore <编号> 恢复
uv run xiaodou-memory revise <编号> "<新内容>"          # 更正一条，旧版本留在 history 里
uv run xiaodou-memory merge <编号> <编号>... "<合并后的内容>"   # 并进第一条，其余停用，备注写明并进了哪条
uv run xiaodou-memory tests               # 已标成测试的会话
```

**参考的做法。** Hermes Agent 的数字核对过源码（提交 `10ecd43a`）：两个文件，用户画像 `USER.md` 上限 1375 字符、agent 笔记 `MEMORY.md` 上限 2200 字符，写满时工具报错，让 agent 自己合并；会话开始时渲染成冻结快照，会话内不变；每 10 个用户轮次在后台复盘一次，复盘规则就是上面那几条。OpenClaw 的部分只来自官方文档网页，**未核对**源码：每天凌晨定时跑 light、REM、deep 三个阶段；按召回次数、查询多样性、新近度等六项加权打分，过门槛才写进长期记忆；改写前把旧版本存进 SQLite；一次改写丢掉的旧条目不超过 25%。小豆没照搬的：前台写记忆（实时语音模型不该为写记忆占回合）、六项打分和三阶段（小豆没有召回数据，事实只有几十条）、固定钟点（电脑可能不在线）、外接记忆服务、向量检索、性格画像、声纹识别。

## 术语表

语音识别和前台模型会把人名、产品名写成同音字。术语表记下用户纠正过的写法，之后所有环节都用对的写法。

**存储。** `tasks.db` 的 `glossary` 表（`glossary.py`），一行是一个词条的一个版本：正确写法、错写（可多个）、只在哪些词出现时替换（可选）、说明、状态（生效或停用）。和事实表一样只追加：触发器拦住更新和删除，一个词条的当前状态是它最新的一行。术语不是事实：不占前台的事实字数，提炼不读也不改它。

**语音纠正。** 用户说「不是张山，是张珊」「珊是珊瑚的珊」时，前台照常调 `handle_request`，System One 判为简单，快答模型调 `spelling` 工具（`right`、`wrong`、`note`）。正确写法或某个错写已在表里时，改那个词条：新写法成为正确写法，旧的正确写法并入错写；否则新增。纠正事实（「不对，猫是三岁」）仍走 `correct`，写进事实表。

**使用。** 三处生效：

- 后台：`handle_request` 收到请求后，先用代码把错写换成正确写法，再判定、选目录、建任务。快答的上下文和交给执行者的最近记录也一样替换。磁带的 `request` 行保留前台转来的原文，`data.fixed` 记替换后的文字，`data.replaced` 记换了什么。
- 前台：开会话时，生效词条写进 `instructions` 的单独一段（「这些名字和词的正确写法」），整条放入，总长不超过 `glossary.front_chars`（默认 300 字），和事实的 600 字分开算。
- 云端识别：没有接。见 `docs/open-questions.md`「识别热词」。

一次真实出错里，云端识别写对了，是前台模型转述给 `handle_request` 时换成了同音字。所以前台那段提示和后台的代码替换是主要防线。

**误伤保护。** 错写可能是正常词语，有三道保护：

- 错写至少 2 个字，1 个字的直接拒绝。
- 错写在以前用户说过的话里出现过 3 次以上，记的时候提醒「可能是常用词」：语音工具让小豆转告用户，命令行打印提醒。
- 词条可以带 `only_when`（命令行 `--only-when`）：只有文字里同时出现这些词时才替换，例如只在提到「聊天」「微信」时替换某个名字。

替换时，已经是正确写法的地方不动（正确写法包含错写时不会重复替换）。替换错了，用命令行 `retire` 停用，或 `revise` 加 `--only-when`。

**命令行。** `uv run xiaodou-memory terms list [--all]`、`terms add "<正确写法>" --wrong "<错写>" [--note ...] [--only-when ...]`、`terms revise <n>`、`terms retire <n>`、`terms restore <n>`、`terms history <n>`。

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
| `session.start` / `session.end` | 会话 | 触发方式、设备是否播了唤醒应答（`ack`）、结束原因、时长。因空闲结束时另带：`last_voice_ago_s`（距小豆最后出声）、`last_user_ago_s`（距最后一次用户说话的迹象）、`user_talking`、`tools_running`、`cap`（是否因 `max_listen_s` 上限而关） |
| `user.speech_start` / `user.text` / `user.speech_failed` | Seeduplex | 用户开口、识别文本、识别失败 |
| `session.idle_held` | 会话 | 小豆已满 `idle_timeout_s` 没出声，但用户在说话或工具在跑，会话不关。每段只记一次 |
| `assistant.audio_start` / `audio_done` / `canceled` / `text` | Seeduplex | 小豆出声时刻、回复文本。每轮时延 = `user.text` 到下一个 `assistant.audio_start` |
| `tool.call` / `tool.result` | Seeduplex | 工具名、参数、耗时、结果 |
| `route` / `quick` | 前台 | System One 判定结果、置信度、耗时；快答耗时 |
| `task.submitted` / `started` / `finished` | 前台、调度器 | 任务时长、执行轮数、费用（美元）、链接或错误；`started` 带执行者的工作目录 `cwd` |
| `task.workdir` / `task.workdir_missing` | 调度器 | 选目录：任务号、选中的目录（`null` 是默认目录）、候选数、耗时、理由、回退原因（`none_fit` / `missing` / `error`）；选中的路径不存在 |
| `announce` | Seeduplex | 播报内容、是否完整播完 |
| `push.request` | 前台 | 任务做完时没有会话，请待机的设备开会话（`session.start` 的触发方式是 `push`） |
| `task.list` | 前台 | `list_tasks` 的关键词和返回的任务号 |
| `task.acknowledged` | 前台 | 用户表示知道了的任务号，之后不再播报 |
| `display.text` | 会话 | 下发给设备屏幕的文字字数和角色：`assistant` 回复、`user` 用户的话、`thinking` 等待中的「…」（`reply.text`） |
| `memory.dream.start` / `memory.dream.end` / `memory.dream.rejected` | 提炼 | 触发原因、读了多少条、跳过多少测试记录、各类操作数、游标、生效事实总字数、耗时；整次作废的原因 |
| `memory.fact` | 提炼、前台、命令行 | 事实的新增、改写、补依据、转为生效、停用、恢复：编号、种类、状态、文字、由谁写 |
| `memory.filtered` | 提炼、前台、命令行 | 被敏感内容过滤拦下的写入：原因、字数（不记原文） |
| `memory.front` / `memory.back` | Seeduplex、前台 | 前台这次带了几条事实、多少字、几条因超出上限没带、`instructions` 总字数；后台快答带了几条 |
| `memory.test_session` | 命令行 | 被标成测试的会话 |
| `glossary.term` | 语音、命令行 | 词条的新增、修改、停用、恢复：正确写法、错写、限定语境 |
| `glossary.voice` | 前台 | 语音纠正写法：词条号、新增还是修改、常用词提醒 |
| `glossary.applied` | 前台 | 请求里的错写被替换：原文、替换后、换了什么 |
| `glossary.front` | Seeduplex | 开会话时带了几条术语、多少字、几条超出上限 |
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

空闲由后台判断，意思是双方都没声音。三件事都满足才开始计时：没有有声的下行音频（峰值低于 `VOICE_PEAK` 算静音，按设备预计播完时刻算）；没有新的用户识别事件（`transcription.started`、`delta`、`completed`、`failed`）；没有工具调用在跑。从三者中最晚的一刻起满 `session.idle_timeout_s`（默认 30 秒），关闭会话。用户说完后，小豆仍有完整的 `idle_timeout_s` 来回答。

用户是否在说，看最后一次识别事件，不看「有 `started` 没 `completed`」。用户说话时，云端每 0.2–0.5 秒发一次 `delta`，说完约 2 秒后发 `completed`（用一段 27 秒的真实录音回放实测）。误触发的 `started` 后面常常没有 `completed`，按开口未结束算会把会话拖到上限。

判断用户说话用云端识别事件，不用上行音量：电视、短视频的声音会让音量一直高，而识别事件只在模型认为有人说话时出现。识别事件也会被电视触发，所以另设上限：小豆满 `session.max_listen_s`（默认 120 秒）没出声，不管云端是否还在听，都关闭会话。一段口述任务通常在一分钟内，120 秒留了一倍余量；电视不停时，一次会话最多多开两分钟。工具在跑时会话不关，但上限照样生效；工具调用 1.5 秒没返回时小豆说「我想一下」，这句也算小豆出声。

关闭时先发 `session.close`。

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
