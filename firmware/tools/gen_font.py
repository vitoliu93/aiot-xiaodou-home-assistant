"""Render the bitmap font for the display component.

uv run --with pillow python tools/gen_font.py LXGWWenKaiMono-Medium.ttf components/display/font24.bin

Glyphs: printable ASCII (12 px wide), GB2312 level-1 hanzi and common CJK punctuation (24 px wide), all 24 px high.
File layout (little endian): u32 count | u16 codepoint[count], sorted | u8 width[count] | 72-byte bitmap[count].
Each bitmap row is 3 bytes, MSB first. LXGW WenKai is under the SIL Open Font License.
"""

import struct
import sys

from PIL import Image, ImageDraw, ImageFont

SIZE = 24
PUNCT = "，。！？、：；「」『』（）《》〈〉【】“”‘’…—·～％＋－＝￥"


def charset() -> list[str]:
    chars = {chr(c) for c in range(0x20, 0x7F)} | set(PUNCT)
    for hi in range(0xB0, 0xD8):
        for lo in range(0xA1, 0xFF):
            try:
                chars.add(bytes([hi, lo]).decode("gb2312"))
            except UnicodeDecodeError:
                pass
    return sorted(chars, key=ord)


def render(font, ch: str) -> tuple[int, bytes]:
    width = SIZE // 2 if ord(ch) < 0x80 else SIZE
    img = Image.new("L", (width, SIZE), 0)
    ImageDraw.Draw(img).text((width / 2, SIZE / 2), ch, font=font, fill=255, anchor="mm")
    px = img.load()
    out = bytearray(3 * SIZE)
    for y in range(SIZE):
        for x in range(width):
            if px[x, y] >= 110:
                out[y * 3 + x // 8] |= 0x80 >> (x % 8)
    return width, bytes(out)


def main(font_path: str, out_path: str) -> None:
    font = ImageFont.truetype(font_path, SIZE - 2)
    chars = charset()
    glyphs = [render(font, ch) for ch in chars]
    with open(out_path, "wb") as f:
        f.write(struct.pack("<I", len(chars)))
        f.write(b"".join(struct.pack("<H", ord(c)) for c in chars))
        f.write(bytes(w for w, _ in glyphs))
        f.write(b"".join(b for _, b in glyphs))
    print(f"{len(chars)} glyphs -> {out_path}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
