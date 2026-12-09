# -*- coding: utf-8 -*-
"""绘制 c/w 字母标，并生成 Web 与桌面端所需的全部图标。

源：本脚本里的 `draw_mark()`——一条开口的 c 加一条折线 w，墨绿 #1F3A33。
所有产物都由它按目标尺寸重新绘制 / 缩放，不存在「先存一张大图再到处缩」的糊边。

产物：

| 文件 | 用途 |
| --- | --- |
| `web/public/android-chrome-512x512.png` | Web 端应用图标（纸色圆角块 + 字标） |
| `web/public/android-chrome-192x192.png` / `apple-touch-icon.png` | 侧栏品牌块、iOS 主屏 |
| `web/public/android-chrome-192x192-dark.png` | 应用内深色主题的侧栏品牌块（墨绿底反白） |
| `web/public/favicon-16x16.png` / `favicon-32x32.png` / `favicon.ico` | 浏览器标签页 |
| `build/icon.ico` | Windows 应用图标（16–256 多尺寸） |
| `build/icon.icns` | macOS 应用图标 |
| `build/icon.png` | 1024×1024，Linux 与兜底 |
| `build/icons/*.png` | Linux 桌面图标集（16–512） |

应用图标采用「纸色圆角块 + 墨绿字标」：任务栏、深色桌面与浅色桌面上都能看清。
桌面端没有系统托盘，所以这里不再产出托盘图。

用法：`python desktop/scripts/build_icons.py`
"""

from __future__ import annotations

import math
import struct
import sys
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw


def _use_utf8_console() -> None:
    """把 stdout/stderr 切成 UTF-8。

    为什么需要：Windows 上 Python 的 stdout 默认跟随控制台代码页（cp936 / cp1252），
    这个脚本会 print 中文，在 GitHub Actions 的 Windows runner 上直接抛
    `UnicodeEncodeError: 'charmap' codec can't encode characters`，构建第一步就红。
    在本地 Windows 终端里通常不炸（代码页是 936），所以这个问题只在 CI 暴露。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except (ValueError, OSError):  # 已被重定向到不支持改编码的对象
            pass


_use_utf8_console()

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "web" / "public"
OUT = ROOT / "desktop" / "build"

# 字标画布与超采样倍数：先用 4 倍尺寸画，再缩到目标尺寸，边缘才干净。
MARK_CANVAS = 1024
SUPERSAMPLE = 4

# 裁掉留白后的源字形，main() 里赋值。
_GLYPH: Image.Image | None = None

WIN_ICO_SIZES = [16, 24, 32, 48, 64, 128, 256]
LINUX_SIZES = [16, 24, 32, 48, 64, 128, 256, 512]
MAC_ICNS_SIZES = [16, 32, 64, 128, 256, 512, 1024]


def write_ico(path: Path, images: list[Image.Image]) -> None:
    """手写 ICO 容器，每帧都是独立渲染的 PNG。

    为什么不用 `Image.save(..., sizes=[...])`：Pillow 的 ICO 写入器是拿**同一张图**
    缩放成多个尺寸，小图放进大会糊，大图缩到 16 也会丢细节。这里每帧都由
    `compose_*` 按目标尺寸单独渲染，再按 ICO 结构拼起来，每个尺寸都是清晰的。
    """
    blobs: list[bytes] = []
    for img in images:
        buf = BytesIO()
        img.save(buf, "PNG", optimize=True)
        blobs.append(buf.getvalue())

    count = len(images)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    entries = bytearray()
    for img, blob in zip(images, blobs):
        w, h = img.size
        entries += struct.pack(
            "<BBBBHHII",
            0 if w >= 256 else w,
            0 if h >= 256 else h,
            0, 0, 1, 32, len(blob), offset,
        )
        offset += len(blob)

    path.write_bytes(header + bytes(entries) + b"".join(blobs))



def _draw_mark(size: int = MARK_CANVAS) -> Image.Image:
    """画 c/w 字标：左侧开口圆环的 c，右侧三条折线的 w，圆头圆角。

    为什么用几何描边而不是字体：字标必须是自有形状，换机器、换字体都不会变；
    而且圆头端点、开口角度、字距都能逐个调，缩小后比现成字体更稳。
    """
    big = size * SUPERSAMPLE
    canvas = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    k = big / MARK_CANVAS
    stroke = 112 * k

    def cap(x: float, y: float) -> None:
        rad = stroke / 2
        draw.ellipse((x - rad, y - rad, x + rad, y + rad), fill=INK)

    # c：开口圆环，缺口朝向 w；arc 的线宽向圆心内缩，圆头落在描边中线上。
    cx, cy, r = 292 * k, 512 * k, 150 * k
    start, end = 48, 312
    draw.arc((cx - r, cy - r, cx + r, cy + r), start=start, end=end, fill=INK, width=int(stroke))
    for angle in (start, end):
        rr = r - stroke / 2
        cap(cx + rr * math.cos(math.radians(angle)), cy + rr * math.sin(math.radians(angle)))

    # w：三条折线，与 c 之间留一个很窄的呼吸位，缩小后仍是一个整体。
    points = [
        (508 * k, 392 * k),
        (572 * k, 646 * k),
        (636 * k, 486 * k),
        (700 * k, 646 * k),
        (764 * k, 392 * k),
    ]
    draw.line(points, fill=INK, width=int(stroke), joint="curve")
    for x, y in points:
        cap(x, y)

    return canvas.resize((size, size), Image.LANCZOS)


def load_glyph() -> Image.Image:
    """画一份字标并裁到内容边界，去掉四周留白。"""
    img = _draw_mark()
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    return img


def tint(img: Image.Image, color: tuple[int, int, int]) -> Image.Image:
    """保留 alpha 形状，把颜色换成指定色（深色主题图标靠它反白）。"""
    out = Image.new("RGBA", img.size, (*color, 0))
    out.putalpha(img.getchannel("A"))
    return out


# 应用图标配色：纸色圆角块 + 墨绿字标。
PAPER = (250, 247, 240)  # #FAF7F0
INK = (31, 58, 51)  # #1F3A33

# 安装器页面是纯白（与 installer.nsh 的 MUI_BGCOLOR "FFFFFF" 同一份事实），
# 位图铺白底贴上去才不露矩形边界。
INSTALLER_BG = (255, 255, 255)  # #FFFFFF


def rounded_plate(size: int, color: tuple[int, int, int] = PAPER) -> Image.Image:
    """圆角块：应用图标与 favicon 的底，圆角比例固定，各尺寸看起来一致。"""
    big = size * SUPERSAMPLE
    canvas = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    radius = int(big * 0.23)
    draw.rounded_rectangle((0, 0, big - 1, big - 1), radius=radius, fill=color)
    return canvas.resize((size, size), Image.LANCZOS)


def compose_app(size: int, dark: bool = False) -> Image.Image:
    """应用图标：纸色圆角块 + 墨绿字标（宽度占 74%，四周留呼吸位）。

    `dark=True` 出的是应用内深色主题用的小图标：墨绿底 + 纸色字标，
    避免一块亮纸色在深色侧栏里抢走视线；系统图标仍用浅色版。
    """
    if _GLYPH is None:
        raise SystemExit("源字形尚未载入")
    plate = rounded_plate(size, INK if dark else PAPER)
    target_w = max(1, int(round(size * 0.74)))
    target_h = max(1, int(round(_GLYPH.height * target_w / _GLYPH.width)))
    mark = _GLYPH.resize((target_w, target_h), Image.LANCZOS)
    if dark:
        mark = tint(mark, PAPER)
    plate.alpha_composite(mark, ((size - target_w) // 2, (size - target_h) // 2))
    return plate


def fit_glyph(glyph: Image.Image, height: int) -> Image.Image:
    """按高度等比缩放字标，宽度跟着长宽比走（字标是横宽的，不能塞进正方形）。"""
    width = max(1, int(round(glyph.width * height / glyph.height)))
    return glyph.resize((width, height), Image.LANCZOS)


def installer_badge(glyph: Image.Image, size: int) -> Image.Image:
    """安装器用的图标：墨绿圆角块 + 纸色字标。

    白纸页面上的「纸色块 + 墨色字」没有边界，logo 会散在背景里；反过来用
    墨色块把字标框住，小到 24px 也是一个完整的图形。这与应用内深色主题的
    品牌块同款，两处看到的是同一个图标，而不是「安装包一个样、应用里一个样」。
    """
    plate = rounded_plate(size, INK)
    target_h = max(1, int(round(size * 0.40)))
    mark = tint(fit_glyph(glyph, target_h), PAPER)
    plate.alpha_composite(
        mark, ((size - mark.width) // 2, (size - mark.height) // 2)
    )
    return plate


def installer_header_bmp(glyph: Image.Image) -> Image.Image:
    """安装器页眉图（150×57）：纯白底 + 右上角一枚 40px 应用图标。

    对应 WorkBuddy 安装器：每页标题在左、图标在右，除此之外页眉是空的。
    位图用 MUI_HEADERIMAGE_RIGHT 贴在页眉右端，底色必须与 MUI_BGCOLOR
    完全一致，否则会留下看得见的矩形；图标自己留 12px 右边距，
    不贴死窗口边缘。
    """
    canvas = Image.new("RGB", (150, 57), INSTALLER_BG)
    badge = installer_badge(glyph, 40)
    canvas.paste(
        badge,
        (150 - 12 - badge.width, (57 - badge.height) // 2),
        mask=badge.getchannel("A"),
    )
    return canvas


def installer_sidebar_bmp(glyph: Image.Image) -> Image.Image:
    """完成页左侧图（164×314）：纯白底 + 居中的大应用图标（128px）。

    对应 WorkBuddy 安装器的完成页 —— 左边一枚大图标，右边是「安装完成」
    标题与正文。位图里不叠字标、标语或版本号：这一屏的视觉重量只给图标，
    字都由 NSIS 在右侧排。
    """
    canvas = Image.new("RGB", (164, 314), INSTALLER_BG)
    badge = installer_badge(glyph, 128)
    canvas.paste(
        badge,
        ((164 - badge.width) // 2, (314 - badge.height) // 2),
        mask=badge.getchannel("A"),
    )
    return canvas

def write_web_icons() -> None:
    """把同一套应用图标写回 Web 端，favicon / 主屏图标不会与桌面端分叉。"""
    WEB.mkdir(parents=True, exist_ok=True)
    compose_app(512).save(WEB / "android-chrome-512x512.png", "PNG", optimize=True)
    compose_app(192).save(WEB / "android-chrome-192x192.png", "PNG", optimize=True)
    compose_app(192, dark=True).save(
        WEB / "android-chrome-192x192-dark.png", "PNG", optimize=True
    )
    compose_app(180).save(WEB / "apple-touch-icon.png", "PNG", optimize=True)
    compose_app(32).save(WEB / "favicon-32x32.png", "PNG", optimize=True)
    compose_app(16).save(WEB / "favicon-16x16.png", "PNG", optimize=True)
    write_ico(WEB / "favicon.ico", [compose_app(s) for s in (16, 32, 48)])


def main() -> None:
    global _GLYPH

    OUT.mkdir(parents=True, exist_ok=True)
    glyph = load_glyph()
    _GLYPH = glyph
    print(f"源字形：{glyph.size[0]}×{glyph.size[1]}")

    # ---- Web 端图标（侧栏品牌块、favicon、iOS 主屏）----
    write_web_icons()
    print("✅ web/public：android-chrome 512/192、apple-touch-icon、favicon 32/16/ico")

    # ---- 应用图标 ----
    compose_app(1024).save(OUT / "icon.png", "PNG")
    print("✅ icon.png（1024，macOS / Linux 兜底）")

    write_ico(OUT / "icon.ico", [compose_app(s) for s in WIN_ICO_SIZES])
    print(f"✅ icon.ico（{', '.join(map(str, WIN_ICO_SIZES))}）")

    try:
        compose_app(1024).save(
            OUT / "icon.icns", "ICNS", sizes=[(s, s) for s in MAC_ICNS_SIZES]
        )
        print("✅ icon.icns（macOS）")
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️  icon.icns 生成失败（Pillow 版本限制），交给 electron-builder 从 icon.png 转：{exc}")

    # ---- Linux 图标集 ----
    linux_dir = OUT / "icons"
    linux_dir.mkdir(exist_ok=True)
    for size in LINUX_SIZES:
        compose_app(size).save(linux_dir / f"{size}x{size}.png", "PNG")
    print(f"✅ icons/（{', '.join(f'{s}x{s}' for s in LINUX_SIZES)}）")

    # ---- NSIS 安装器位图（150×57 页眉 / 164×314 侧栏，24-bit 无 alpha）----
    installer_header_bmp(glyph).save(OUT / "installerHeader.bmp", "BMP")
    installer_sidebar_bmp(glyph).save(OUT / "installerSidebar.bmp", "BMP")
    print("✅ installerHeader.bmp（150×57）/ installerSidebar.bmp（164×314）")


if __name__ == "__main__":
    main()
