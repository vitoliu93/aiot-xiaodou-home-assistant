# 待核实项

动手到对应步骤前先查官方文档或实测。确认后把结论写进对应文档，并删掉本条。

| 项 | 影响模块 | 说明 |
| --- | --- | --- |
| 云端打断的时延 | `cloud/realtime` | 实测（合成语音）用户插话后约 1.4 秒发出 `interrupt`。设备侧本地 VAD 判定会更快，第 6 步联调时对比 |
| 每轮回复时延 | `cloud/realtime`、`tasks/` | 实测（合成语音）：闲聊约 3 秒。可缓存城市坐标；经济版模型慢的话换 `deepseek-v4-1-flash-261017` |
| 播报会不会进对话上下文 | `cloud/realtime` | `speech_text_buffer.commit` 能在会话中途念出文字（实测 2.2 秒语音），但用户接着问「详细说说」时模型是否知道播过什么，没验证 |
| 快答时延 | `tasks/` | 实测（天气，分段计时）：判定 0.3–0.7 秒，方舟选工具 1.1 秒，天气接口 1.8 秒（城市经纬度已缓存，同城再问约 0.7 秒）。判定和方舟选工具可以并行，再省约 0.5 秒，代价是复杂任务多一次方舟调用 |
| 天气工具结果的大小 | `skills/weather.py` | 当前约 150 字节，Seeduplex 的上下文上限 64K tokens，暂不受限 |
| 设备停麦时的保活 | `cloud/realtime` | 已实现 `mute()`（`input_audio_mute.commit` / `unmute`），设备何时停麦还没定 |
| POC 开发板引脚 | `firmware/` | 按 ESP32-S3-BOX-3 填 `audio_io` 和 `sdkconfig.defaults` |
