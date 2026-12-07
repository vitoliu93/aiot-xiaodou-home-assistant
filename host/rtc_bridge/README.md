# rtc_bridge

C++ 小进程，用火山 RTC macOS C++ SDK 入房，承担 Python 后台做不了的音频进出。

- 入房：用后台传来的 `room_id`、`user_id`、`token`。
- 上行：从 Unix socket 收 16 kHz PCM，按 10 ms 一帧调 `pushExternalAudioFrame`。
- 下行：通过自定义音频渲染取 AI 的声音，写回 Unix socket。

SDK 放在 `third_party/`（已忽略，不进仓库）。下载地址见火山 RTC「获取 SDK」文档。接口细节先看 [docs/open-questions.md](../../docs/open-questions.md)。
