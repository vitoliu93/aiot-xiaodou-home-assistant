#pragma once

/* 播放缓冲；打断时 playback_flush() 立即清空并停止出声。 */

void playback_init(void);
void playback_flush(void);
