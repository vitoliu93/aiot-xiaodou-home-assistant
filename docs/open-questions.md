# 待核实项

动手到对应步骤前先查官方文档确认。确认后把结论写进对应文档，并删掉本条。

| 项 | 影响模块 | 说明 |
| --- | --- | --- |
| RTC macOS C++ SDK 的自定义音频采集和渲染 | `host/rtc_bridge` | 已查到 Native SDK 支持 `pushExternalAudioFrame`（v3.40+，每 10 ms 一次）。还需确认 macOS ARM 版的外部渲染接口名，以及无界面进程能否入房 |
| 混合编排下工具调用怎么到达后台 | `cloud/rtc` | 工具调用请求和结果回传走 RTC 房间消息还是服务端回调，没确认 |
| `LLMConfig.MCP` 能否访问家里电脑 | `mcp/` | MCP Server 由火山云端访问，要求支持 SSE。家里电脑没有公网地址时不可达。不可达就只用 `LLMConfig.Tools` |
| 空闲超时字段 | `session/` | 以 `StartVoiceChat` 文档为准，不臆造字段名 |
| 天气数据源 | `skills/weather.py` | 选一个公开天气 API |
| 路径 B 的静音 / 取消静音事件名 | `cloud/realtime` | 按 Seeduplex 接入必读实现保活 |
| POC 开发板 | `firmware/` | 任意带 I2S 麦克风和扬声器的 ESP32-S3 板；引脚写进 `sdkconfig.defaults` 和 `audio_io` |
