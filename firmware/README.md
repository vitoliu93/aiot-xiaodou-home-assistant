# 小豆设备固件

目标板：ESP32-S3-BOX-3。固件只管麦克风、扬声器和局域网连接，协议见 `docs/protocol.md`。

## 模块

- `audio_io`：乐鑫 BSP `esp-box-3` 驱动 ES7210 和 ES8311。采样率 16 kHz。ES7210 以 TDM 输出 4 个 16 位槽，I2S 按 2 个 32 位槽读取。 喇叭音量 0–100 经 `esp_codec_dev` 默认曲线映射为 −50 到 0 dB（每格 0.5 dB），BSP 再按功放 5 V、DAC 3.3 V 加 3.6 dB 写进 ES8311。默认 85（DAC −3.9 dB），后台可按配置 `device.volume` 下发。约 93 时 DAC 到 0 dB；再往上是数字增益，下行峰值（约 −1.7 dBFS）会削顶，回声消除的参考音随之失真。
- `aec`：ESP-SR AFE，`AFE_TYPE_FD`，AEC 模式 `AEC_MODE_FD_LOW_COST`，开 AGC。输入槽格式默认 `RMNN`：槽 0 是硬件回采参考（ES7210 MIC3），槽 1 和槽 3 是两个麦克风，只用一个。FD 模式收到两路麦克风又关了 SE 时，AFE 不写输出，上行变成满幅噪声。参考通道增益固定 0 dB，跟麦克风一样加 30 dB 会削顶，回声消不掉。同时运行 WakeNet 和 VAD，`AFE_TYPE_FD` 下唤醒正常。
- `wake`：唤醒词（`wn9s_nihaoxiaozhi`）和 BOX-3 的 BOOT 键（GPIO0）。单击开会话，会话中单击打断，长按结束会话。
- `display`：屏幕亮表示在听。唤醒词、BOOT 键或后台 `session.request` 开会话时，设备本地马上开背光，回到待机时关背光并清掉文字。绿底黑字，分两块：上方是用户这句话（`reply.text` 的 `role: user`），开头加「用户：」，太长时只留 2 行，前缀留在第一行，被挤掉的开头换成「…」，同时清掉上一条回复；下面一条整屏宽的横线；横线下是小豆的回复，开头加「小豆：」，比剩下的行数长时按朗读速度翻页，用户的话和横线不动。前缀只在每段开头出现一次。没有用户的话时不画横线。屏幕上还没有文字时（唤醒后、被打断后），屏幕中间是一个 1 bit 小生物（24×24 放大 4 倍，每 400 ms 一步，偶尔眨眼、跳一下，只重画它所在的行）。前台等工具结果时（`role: thinking`），回复区左边是 2 倍大的小生物，右边三个轮流变多的黑点，开始回答或被打断时清掉。被打断时清掉全部文字。一轮回答说完后，回复文字留在屏幕上，小生物不回来，直到被打断或下次开会话。小生物的位图是 `creature.bin`（放在 flash），由 `tools/gen_creature.py` 从脚本里的字符画生成，改字符画再运行一次就能换形象，加 `--preview x.png` 出预览图。字库是 `font24.bin`（24 px，ASCII、GB2312 一级汉字和常用标点，共 3882 个字形，284 KB，放在 flash），由 `tools/gen_font.py` 从 LXGW WenKai Mono Medium（https://github.com/lxgw/LxgwWenKai）渲染生成；缺字留空。原字体按 SIL Open Font License 1.1 发布，许可全文随字库放在 `components/display/OFL.txt`。`font24.bin` 是改动过的点阵版本，不使用原字体的保留名称作为字体名。不用 LVGL：只需要显示文字，自己画省下约 200 KB 固件和 LVGL 的内部 RAM 缓冲。绘制用 4 行一条的 DMA 缓冲（2.5 KB，画完释放），任务栈放在 PSRAM。
- `playback`：约 1 秒的环形缓冲，攒够 150 ms 才开始播放。`playback_flush()` 清空缓冲并静音功放。
- `lan_link`：Wi-Fi STA、mDNS 解析、WebSocket 客户端。认识的 Wi-Fi 有两处来源：`sdkconfig` 里最多两个，串口命令 `wifi add` 加的最多 8 个（存在 NVS）。开机先连上次连上的网络（NVS 里的 `last`），连不上再扫描，连信号最强的已知网络。断开后同一网络重试 3 次，再重新扫描；附近没有已知网络时每 5 秒扫一次，第一次打印附近的 Wi-Fi。后台地址先用上次连上的地址（NVS，只在和板子同网段时用），连不上再走 mDNS；mDNS 返回多个地址时，优先选和板子同网段的地址（Mac 也会报网桥等网卡的地址）。断线后每 1 秒重连。发送方持锁使用 WebSocket 客户端，断线后管连接的任务先持锁清空客户端指针，再停止和销毁客户端；否则会话中后台断开时，采集任务会在已销毁的客户端上发送音频，设备崩溃重启（`LoadProhibited`）。客户端自己的任务在分发事件时持有内部锁，它里面的发送不拿这把锁。崩溃现场存进 `coredump` 分区，用 `idf.py coredump-info` 读取。开机到连上后台的时间见遥测 `link_ms`：在办公室网络实测，上次的网络和地址都还在时约 2 秒；大约四次里有一次，连上 Wi-Fi 后约 5–10 秒内连不通电脑（TCP 超时，mDNS 也没回应），原因没确定。
- `main/console.c`：USB 串口命令。`wifi add <ssid> [password]`、`wifi del <ssid>`、`wifi list`（不显示密码），`wake` 等于听到一次唤醒词，用于测试。Mac 上用 `tools/wifi.py` 发命令。
- `main/session.c`：待机、等待开始、会话中三个状态。没连上后台时，唤醒词或 BOOT 键不开会话，改播「我还没连上电脑，稍等一下。」（`main/offline.pcm`，约 2.1 秒，`make_prompts.py --only offline` 生成），遥测计入 `offline_wakes`。比播放缓冲长的提示音按播放速度分段送入，不溢出。上行按 20 ms（640 字节）一帧发送。 唤醒词开会话时，先从 flash 播一声「诶？」（`main/wake_ack.pcm`，450 ms，有声部分约 380 ms，音调上扬，由 `host/tools/make_prompts.py` 用小豆的云端音色合成），不等云端会话建好；它走正常播放通路，回声消除照常有参考音。从唤醒到喇叭出声约 65–80 ms（遥测 `ack_ms`）。播放期间（含 200 ms 余量）不跑唤醒词检测，不会再次唤醒；上行照常发送，应答由回声消除去掉，不再额外静音。实测回声消除在应答期间常把输出整段压成 0，有时又漏出很大的残留（RMS 8000–15500，云端 5 次都没转写），所以盖在应答上说的话仍会丢；等「诶？」说完再开口不丢。`CONFIG_XIAODOU_WAKE_ACK_MUTE_UPLINK` 打开时，播放期间上行改发静音，盖在应答上的话会丢，默认关。BOOT 键和 `push` 开的会话不播。`CONFIG_XIAODOU_WAKE_ACK` 可关，默认开。「诶？」和后台的「我想一下」（`host/src/xiaodou_host/assets/thinking.pcm`）是用火山引擎豆包实时语音合成的小豆音色录音，使用受火山引擎服务条款约束；换音色后用 `make_prompts.py` 重新生成。
- `main/telemetry.c`：设备会上报遥测，后台用 `xiaodou-logs` 查看。

## 烧录与配置

需要 ESP-IDF v5.5。在 `firmware/` 下执行：

```sh
. ~/esp/esp-idf/export.sh
idf.py set-target esp32s3
idf.py menuconfig        # Xiaodou 菜单：Wi-Fi SSID、密码（可填第二个）、后台主机名
idf.py build
idf.py -p <串口> flash monitor
```

后台主机名默认 `xiaodou-host.local`。填 Mac 的本地主机名（系统设置 → 通用 → 共享），或直接填 IPv4 地址。Wi-Fi 凭证只存在本机的 `sdkconfig` 和设备 NVS，`sdkconfig` 已被忽略，不要提交。

换到新的 Wi-Fi 不用重新编译。插上 USB，在仓库根目录执行：

```sh
uv run --with pyserial firmware/tools/wifi.py add "<ssid>" "<password>"
uv run --with pyserial firmware/tools/wifi.py list
uv run --with pyserial firmware/tools/wifi.py del "<ssid>"
```

板子只支持 2.4 GHz。双频路由器分开命名时，填带 2.4G 的那个名字。串口被别的程序（如 `idf.py monitor`）占着时，命令收不到回应。

## 唤醒词

POC 用乐鑫现成模型「你好小智」（`wn9s_nihaoxiaozhi`）。「小豆小豆」要定制唤醒模型，POC 不做。
