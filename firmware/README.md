# 小豆设备固件

目标板：ESP32-S3-BOX-3。固件只管麦克风、扬声器和局域网连接，协议见 `docs/protocol.md`。

## 模块

- `audio_io`：乐鑫 BSP `esp-box-3` 驱动 ES7210 和 ES8311。采样率 16 kHz。ES7210 以 TDM 输出 4 个 16 位槽，I2S 按 2 个 32 位槽读取。
- `aec`：ESP-SR AFE，`AFE_TYPE_FD`，AEC 模式 `AEC_MODE_FD_LOW_COST`。输入槽格式默认 `RMNM`：麦克风加硬件回采参考。同时运行 WakeNet 和 VAD。
- `wake`：唤醒词（`wn9s_nihaoxiaozhi`）和 BOX-3 的 BOOT 键（GPIO0）。单击开会话，会话中单击打断，长按结束会话。
- `playback`：约 1 秒的环形缓冲，攒够 150 ms 才开始播放。`playback_flush()` 清空缓冲并静音功放。
- `lan_link`：Wi-Fi STA、mDNS 解析、WebSocket 客户端。断线后每 2 秒重连。
- `main/session.c`：待机、等待开始、会话中三个状态。上行按 20 ms（640 字节）一帧发送。
- `main/telemetry.c`：设备会上报遥测，后台用 `xiaodou-logs` 查看。

## 烧录与配置

需要 ESP-IDF v5.5。在 `firmware/` 下执行：

```sh
. ~/esp/esp-idf/export.sh
idf.py set-target esp32s3
idf.py menuconfig        # Xiaodou 菜单：Wi-Fi SSID、密码、后台主机名
idf.py build
idf.py -p <串口> flash monitor
```

后台主机名默认 `xiaodou-host.local`。填 Mac 的本地主机名（系统设置 → 通用 → 共享），或直接填 IPv4 地址。Wi-Fi 凭证只存在本机的 `sdkconfig`，该文件已被忽略，不要提交。

## 唤醒词

POC 用乐鑫现成模型「你好小智」（`wn9s_nihaoxiaozhi`）。「小豆小豆」要定制唤醒模型，POC 不做。
