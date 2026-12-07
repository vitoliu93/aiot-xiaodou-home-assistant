from datetime import datetime

WEEKDAYS = "一二三四五六日"


def today() -> str:
    now = datetime.now()
    return f"{now:%Y年%-m月%-d日} 星期{WEEKDAYS[now.weekday()]} {now:%H:%M}"
