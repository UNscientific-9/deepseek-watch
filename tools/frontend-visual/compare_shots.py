#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把同一页面改动前/后的两张截图合成一张带标注的对照图。

用法：
    python tools/frontend-visual/compare_shots.py \
      --before .tmp/visual/home-before.png \
      --after .tmp/visual/home-after.png \
      --out .tmp/visual/home-compare.png \
      --title "首页主标题"

默认输出三段式对照：顶部是整页缩略图（红框标出变化位置），下面是每个变化区域的
放大对照，最后标注差异比例。自动找像素差异区域；也可以用 --crop x1,y1,x2,y2
手动指定一个区域。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFont
except ImportError:  # 本地拼图工具的可选依赖；项目测试会在缺失时跳过。
    raise SystemExit("compare_shots.py 需要 Pillow（仅本地拼图用）：python -m pip install pillow") from None

FONT_CANDIDATES = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
)

RED = (210, 45, 45)
DARK = (28, 28, 28)
GRAY = (105, 105, 105)
LIGHT_GRAY = (150, 150, 150)
BORDER = (220, 220, 220)


def draw_textlength(text: str, font) -> float:
    # ImageDraw.textlength 需要一个 draw 实例；这里用临时 1x1 图，避免为测宽再建大图。
    scratch = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    return scratch.textlength(text, font=font)


def _font(size: int):
    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _parse_crop(raw: str) -> tuple[int, int, int, int]:
    parts = [int(item.strip()) for item in raw.split(",")]
    if len(parts) != 4 or parts[2] <= parts[0] or parts[3] <= parts[1]:
        raise SystemExit("--crop 需要 x1,y1,x2,y2 且右下大于左上")
    return parts[0], parts[1], parts[2], parts[3]


def _common_size(before: Image.Image, after: Image.Image) -> tuple[Image.Image, Image.Image]:
    if before.size == after.size:
        return before, after
    width = min(before.width, after.width)
    height = min(before.height, after.height)
    return before.crop((0, 0, width, height)), after.crop((0, 0, width, height))


def _mask(before: Image.Image, after: Image.Image, threshold: int = 10) -> Image.Image:
    diff = ImageChops.difference(before.convert("RGB"), after.convert("RGB")).convert("L")
    return diff.point(lambda value: 255 if value > threshold else 0)


def diff_stats(before: Image.Image, after: Image.Image, *, threshold: int = 10) -> dict:
    """返回像素差异比例与差异像素数。"""
    before, after = _common_size(before, after)
    mask = _mask(before, after, threshold)
    histogram = mask.histogram()
    changed = int(histogram[255]) if len(histogram) > 255 else 0
    total = max(1, before.width * before.height)
    return {
        "changed_pixels": changed,
        "total_pixels": total,
        "ratio": changed / total,
    }


def diff_regions(before: Image.Image, after: Image.Image, *, threshold: int = 10,
                 max_regions: int = 3, merge_gap: int = 24) -> list[tuple[int, int, int, int]]:
    """把像素差异按纵向分段聚成若干变化区域，返回从上到下的包围盒列表。

    先按行投影找出有差异的连续行段，间隔小于 merge_gap 的相邻段合并，再在每段里用
    getbbox() 取横向范围。这样同一处改字不会因为字形笔画断裂被拆成多个框。
    """
    before, after = _common_size(before, after)
    mask = _mask(before, after, threshold)
    overall = mask.getbbox()
    if overall is None:
        return []
    width, height = mask.size
    projection = mask.resize((1, height), Image.Resampling.BOX)
    bands: list[list[int]] = []
    start: int | None = None
    for y in range(height):
        hit = projection.getpixel((0, y)) > 0
        if hit and start is None:
            start = y
        elif not hit and start is not None:
            bands.append([start, y])
            start = None
    if start is not None:
        bands.append([start, height])
    if not bands:
        bands = [[overall[1], overall[3]]]
    merged: list[list[int]] = []
    for band in bands:
        if merged and band[0] - merged[-1][1] <= merge_gap:
            merged[-1][1] = band[1]
        else:
            merged.append(list(band))
    regions: list[tuple[int, int, int, int]] = []
    for y1, y2 in merged:
        band_box = mask.crop((0, y1, width, y2)).getbbox()
        if band_box is None:
            continue
        x1, _, x2, _ = band_box
        if x2 - x1 < 4 or y2 - y1 < 4:
            continue
        regions.append((x1, y1, x2, y2))
    regions.sort(key=lambda box: (box[1], box[0]))
    return regions[:max(1, max_regions)]


def diff_box(before: Image.Image, after: Image.Image, *, threshold: int = 10,
             padding: int | None = None) -> tuple[int, int, int, int] | None:
    """返回像素差异区域的包围盒（已向四周留 padding）；没有差异返回 None。

    padding 不传时按图片比例留白：横向 22%，纵向 8%，避免只框住一个改字。
    """
    before, after = _common_size(before, after)
    width, height = before.size
    mask = _mask(before, after, threshold)
    box = mask.getbbox()
    if box is None:
        return None
    x1, y1, x2, y2 = box
    if padding is None:
        px = max(60, int(width * 0.22))
        py = max(60, int(height * 0.08))
    else:
        px = py = padding
    return (
        max(0, x1 - px),
        max(0, y1 - py),
        min(width, x2 + px),
        min(height, y2 + py),
    )


def _expand_region(box: tuple[int, int, int, int], width: int, height: int) -> tuple[int, int, int, int]:
    """给变化区域留出上下文，避免放大图只剩一个孤零零的字。"""
    x1, y1, x2, y2 = box
    pad_x = max(40, min(120, int(width * 0.06)))
    pad_y = max(24, min(80, int(height * 0.02)))
    return (max(0, x1 - pad_x), max(0, y1 - pad_y), min(width, x2 + pad_x), min(height, y2 + pad_y))


def _fit(image: Image.Image, max_width: int, max_height: int) -> Image.Image:
    """等比缩放到最大宽高内；小图最多放大 2 倍，避免马赛克。"""
    scale = min(max_width / max(1, image.width), max_height / max(1, image.height), 2.0)
    size = (max(1, int(round(image.width * scale))), max(1, int(round(image.height * scale))))
    if size == image.size:
        return image.copy()
    return image.resize(size, Image.Resampling.LANCZOS)


def _draw_number(draw: ImageDraw.ImageDraw, x: int, y: int, number: int, font) -> None:
    radius = 13
    draw.ellipse([x, y, x + radius * 2, y + radius * 2], fill=RED)
    text = str(number)
    width = int(draw_textlength(text, font))
    draw.text((x + radius - width / 2, y + radius - 11), text, font=font, fill="white")


def _draw_label(draw: ImageDraw.ImageDraw, x: int, y: int, text: str, font, color=GRAY) -> None:
    draw.text((x, y), text, font=font, fill=color)


def make_compare(before_path: Path, after_path: Path, out_path: Path, *,
                 title: str = "", subtitle: str = "", crop: str = "",
                 padding: int | None = None, label_before: str = "改动前",
                 label_after: str = "改动后", layout: str = "auto",
                 include_full_page: bool = True, max_regions: int = 3,
                 meta: dict | None = None) -> dict:
    before = Image.open(before_path).convert("RGB")
    after = Image.open(after_path).convert("RGB")
    before, after = _common_size(before, after)
    if crop:
        regions = [_parse_crop(crop)]
    else:
        regions = diff_regions(before, after, max_regions=max_regions)
        if not regions:
            # 与旧行为保持一致：没有任何差异直接报错。
            raise SystemExit("两张截图没有检测到像素差异；请确认是否为同一页面/同一视口")
        regions = [_expand_region(region, before.width, before.height) for region in regions]
    stats = diff_stats(before, after)

    pad = 28
    gap = 18
    canvas_width = max(1100, min(1600, max(before.width + pad * 2, 1180)))
    two_up = layout == "side" or (layout == "auto" and canvas_width >= 980 and before.width >= 700)
    if layout == "stack":
        two_up = False

    title_font = _font(28)
    subtitle_font = _font(15)
    section_font = _font(18)
    label_font = _font(15)
    note_font = _font(13)
    badge_font = _font(14)

    content_width = canvas_width - pad * 2
    column_width = (content_width - gap) // 2 if two_up else content_width

    # 预先算好全页缩略图尺寸，保证前后两张同尺寸。
    thumb_height = 0
    if include_full_page:
        thumb_max_h = 820
        scale = min(column_width / max(1, before.width), thumb_max_h / max(1, before.height))
        thumb_height = max(1, int(round(before.height * scale)))

    # 预计算每个变化区域的放大图尺寸（保持两列一致）。
    zoom_sizes: list[tuple[int, int]] = []
    for x1, y1, x2, y2 in regions:
        region_w, region_h = x2 - x1, y2 - y1
        scale = min(column_width / max(1, region_w), 520 / max(1, region_h), 2.5)
        zoom_sizes.append((max(1, int(round(region_w * scale))), max(1, int(round(region_h * scale)))))

    # 计算画布高度。one_up（stack / 窄图）时前后两张图是上下排的，
    # 预计算必须按两张累加；只算一张会让 footer 和后续放大图画到画布外被裁掉。
    y = pad
    if title:
        y += 42
    if subtitle:
        y += 24
    rows = 1 if two_up else 2
    if include_full_page:
        y += 32 + 24 + (thumb_height + gap) * rows
    for zoom_w, zoom_h in zoom_sizes:
        y += 34 + 24 + (zoom_h + gap) * rows
    y += 28 + pad  # 底部署名 + 留白

    canvas = Image.new("RGB", (canvas_width, y), "white")
    draw = ImageDraw.Draw(canvas)

    y = pad
    if title:
        draw.text((pad, y), title, font=title_font, fill=DARK)
        y += 42
    if subtitle:
        draw.text((pad, y), subtitle, font=subtitle_font, fill=GRAY)
        y += 24
    if not title and not subtitle:
        y += 2

    if include_full_page:
        draw.text((pad, y), "整页对照", font=section_font, fill=DARK)
        y += 32
        label_y = y
        y += 24
        thumb_scale = min(column_width / max(1, before.width), thumb_height / max(1, before.height))
        for index, (label, image) in enumerate(((label_before, before), (label_after, after))):
            x = pad if index == 0 else (pad * 2 + column_width if two_up else pad)
            _draw_label(draw, x, label_y, label + "（整页）", label_font)
            thumb = _fit(image, column_width, thumb_height)
            canvas.paste(thumb, (x, y))
            draw.rectangle([x, y, x + thumb.width - 1, y + thumb.height - 1], outline=BORDER, width=1)
            for number, (x1, y1, x2, y2) in enumerate(regions, 1):
                bx1 = x + int(round(x1 * thumb_scale))
                by1 = y + int(round(y1 * thumb_scale))
                bx2 = x + int(round(x2 * thumb_scale))
                by2 = y + int(round(y2 * thumb_scale))
                draw.rectangle([bx1, by1, bx2, by2], outline=RED, width=3)
                _draw_number(draw, max(x, bx1 - 26), max(y, by1 - 26), number, badge_font)
            if not two_up:
                y += thumb.height + gap
        if two_up:
            y += thumb_height + gap

    for number, ((x1, y1, x2, y2), (zoom_w, zoom_h)) in enumerate(zip(regions, zoom_sizes), 1):
        draw.text((pad, y), "变化 %d（放大）" % number, font=section_font, fill=DARK)
        y += 34
        label_y = y
        y += 24
        for index, (label, image) in enumerate(((label_before, before), (label_after, after))):
            x = pad if index == 0 else (pad * 2 + column_width if two_up else pad)
            _draw_label(draw, x, label_y, label, label_font)
            piece = image.crop((x1, y1, x2, y2))
            if piece.size != (zoom_w, zoom_h):
                piece = piece.resize((zoom_w, zoom_h), Image.Resampling.LANCZOS)
            canvas.paste(piece, (x, y))
            draw.rectangle([x, y, x + zoom_w - 1, y + zoom_h - 1], outline=BORDER, width=1)
            if not two_up:
                y += zoom_h + gap
        if two_up:
            y += zoom_h + gap

    mode = str((meta or {}).get("mode") or "").strip()
    if mode == "scenario":
        footer = "本地完整包回放 · 场景 mock（非线上实时截图）· 仅作直观对照"
    else:
        footer = "本地完整包回放 · 关闭 JS（静态页）· 仅作直观对照"
    if meta:
        bits = [str(value) for key, value in meta.items() if value and key != "mode"]
        if bits:
            footer += " · " + " · ".join(bits)
    footer += " · 像素差异 %.2f%%" % (stats["ratio"] * 100)
    if len(regions) > 1:
        footer += " · %d 处变化" % len(regions)
    draw.text((pad, y), footer, font=note_font, fill=LIGHT_GRAY)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path)
    return {
        "output": str(out_path),
        "crop": list(regions[0]),
        "regions": [list(region) for region in regions],
        "size": list(canvas.size),
        "diff_ratio": round(stats["ratio"], 6),
        "before": str(before_path),
        "after": str(after_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="合成改动前/后截图对照图")
    parser.add_argument("--before", required=True)
    parser.add_argument("--after", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--title", default="")
    parser.add_argument("--subtitle", default="")
    parser.add_argument("--crop", default="", help="x1,y1,x2,y2；不传则自动找差异区域")
    parser.add_argument("--padding", type=int, default=None)
    parser.add_argument("--label-before", default="改动前")
    parser.add_argument("--label-after", default="改动后")
    parser.add_argument("--layout", choices=("auto", "side", "stack"), default="auto")
    parser.add_argument("--no-full-page", action="store_true", help="不显示整页缩略对照")
    parser.add_argument("--max-regions", type=int, default=3, help="最多展示几个变化区域")
    args = parser.parse_args()
    result = make_compare(
        Path(args.before), Path(args.after), Path(args.out),
        title=args.title, subtitle=args.subtitle, crop=args.crop,
        padding=args.padding, label_before=args.label_before,
        label_after=args.label_after, layout=args.layout,
        include_full_page=not args.no_full_page, max_regions=args.max_regions,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
