#!/usr/bin/env python3
"""画当前 AI 图片流水线图（PNG）。批量只生成，finalize 换脸 + 1 次 QC。"""
from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT = "/System/Library/Fonts/Hiragino Sans GB.ttc"


def font(size: int, bold: bool = False):
    return ImageFont.truetype(FONT, size, index=2 if bold else 0)


def box(draw, x, y, w, h, title, sub, fill, border, title_size=24):
    draw.rounded_rectangle(
        [x, y, x + w, y + h], radius=14, fill=fill, outline=border, width=2
    )
    draw.text((x + 24, y + 16), title, font=font(title_size, True), fill=(30, 30, 36))
    if sub:
        draw.text((x + 24, y + 52), sub, font=font(18), fill=(85, 85, 95))


def arrow(draw, x1, y1, x2, y2, color=(110, 110, 120), width=3, head=10):
    draw.line([(x1, y1), (x2, y2)], fill=color, width=width)
    if x1 == x2:
        pts = [(x2, y2), (x2 - head, y2 - head), (x2 + head, y2 - head)] if y2 > y1 else [
            (x2, y2), (x2 - head, y2 + head), (x2 + head, y2 + head)]
    else:
        pts = [(x2, y2), (x2 - head, y2 - head), (x2 - head, y2 + head)] if x2 > x1 else [
            (x2, y2), (x2 + head, y2 - head), (x2 + head, y2 + head)]
    draw.polygon(pts, fill=color)


def label(draw, x, y, text, color=(120, 80, 30)):
    draw.text((x, y), text, font=font(17, True), fill=color)


def diamond(draw, cx, cy, w, h, text, fill, border):
    pts = [(cx, cy - h // 2), (cx + w // 2, cy),
           (cx, cy + h // 2), (cx - w // 2, cy)]
    draw.polygon(pts, fill=fill, outline=border)
    draw.line(pts + [pts[0]], fill=border, width=2)
    lines = text.split("\n")
    total = len(lines) * 26
    for i, line in enumerate(lines):
        f = font(21, True)
        tw = draw.textlength(line, font=f)
        draw.text((cx - tw / 2, cy - total / 2 + i * 26), line, font=f,
                  fill=(30, 30, 36))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="run/pipeline_flow.png")
    args = parser.parse_args()

    W, H = 1500, 2300
    img = Image.new("RGB", (W, H), (250, 250, 253))
    d = ImageDraw.Draw(img)

    c_prep = ((234, 240, 249), (110, 145, 190))
    c_paid = ((255, 242, 229), (220, 140, 70))
    c_local = ((232, 247, 236), (75, 160, 110))
    c_qc = ((245, 238, 252), (140, 110, 200))
    c_deliv = ((232, 242, 252), (80, 130, 200))
    c_dec = ((255, 250, 220), (200, 165, 50))

    d.text((60, 30), "AI 图片流水线（当前版）", font=font(38, True), fill=(25, 25, 30))
    d.text((60, 82), "批次只生成衣服/姿势/背景；inswapper 锁脸；最终只跑 1 次 QC",
           font=font(19), fill=(90, 90, 100))
    d.rounded_rectangle([1150, 34, 1430, 86], radius=12,
                        fill=c_local[0], outline=c_local[1], width=2)
    d.text((1170, 46), "每张：1 次图 + 1 次 QC", font=font(20, True), fill=(40, 90, 60))

    x, w = 310, 880
    cx = x + w // 2

    # 0 准备
    d.rectangle([60, 118, 66, 154], fill=c_prep[1])
    d.text((80, 114), "① 准备（每项目一次）", font=font(26, True), fill=(30, 30, 36))
    box(d, x, 165, w, 92, "扫 待生成款式图/ → tasks DB",
        "参考图计划 · 服装关键词 · 长度/版型 · skip_face", *c_prep)
    box(d, x, 282, w, 92, "人脸集：正面 + 角度",
        "浪清 9 张 · 君君 5 张 · 周粥 1 张", *c_prep)
    box(d, x, 399, w, 92, "prepare_masked_models.py",
        "masked_models/index.json：每张模特图 yaw（选同角度脸）", *c_prep)
    arrow(d, cx, 257, cx, 282)
    arrow(d, cx, 374, cx, 399)
    arrow(d, cx, 491, cx, 530)

    # 1 批次：只生成
    d.rectangle([60, 498, 66, 534], fill=c_paid[1])
    d.text((80, 494), "② 换衣批次（付费 · 只生成，不做 QC）",
           font=font(26, True), fill=(30, 30, 36))
    box(d, x, 530, w, 92, "real_front",
        "直接用项目正面真实脸；A 阶段关闭", *c_paid)
    box(d, x, 647, w, 92, "B-2 换衣",
        "[图1 脸, 图2 模特原图, 图3+ 服装×6] → variantB.png", *c_paid)
    box(d, x, 764, w, 92, "只生成，不做 QC",
        "failed_known 重试一次；unknown 停止；不做 B-1、不做 C", *c_paid)
    arrow(d, cx, 622, cx, 647)
    arrow(d, cx, 739, cx, 764)
    arrow(d, cx, 856, cx, 950)

    # 2 finalize
    d.rectangle([60, 918, 66, 954], fill=c_local[1])
    d.text((80, 914), "③ finalize：本地换脸 + 唯一一次 QC", font=font(26, True),
           fill=(30, 30, 36))
    box(d, x, 950, w, 92, "取换衣成品",
        "variantB.png（没有才看 post_swap / variantA）", *c_local)
    box(d, x, 1067, w, 92, "选同角度脸",
        "模特 yaw → 正面 / 左30–90 / 右30–90；无角度图回退正面", *c_local)
    box(d, x, 1184, w, 92, "inswapper 只换脸",
        "本地 CPU · 身体/衣服/背景/眼镜/发饰保持原像素", *c_local)
    box(d, x, 1301, w, 92, "ArcFace 指标",
        "sim_target · sim_original · pose（写入 summary.json）", *c_local)
    arrow(d, cx, 1042, cx, 1067)
    arrow(d, cx, 1159, cx, 1184)
    arrow(d, cx, 1276, cx, 1301)
    arrow(d, cx, 1393, cx, 1470)

    # 3 最终 QC
    d.rectangle([60, 1435, 66, 1471], fill=c_qc[1])
    d.text((80, 1431), "④ 最终 QC 与判定（只有这一次）", font=font(26, True),
           fill=(30, 30, 36))
    box(d, x, 1470, w, 92, "1× 8 项 QC",
        "gemini-3.6-flash · face_identity + 6 项回归项 + pose", *c_qc)
    diamond(d, 750, 1650, 460, 120, "clean_pass?", *c_dec)
    arrow(d, cx, 1562, 750, 1590)
    box(d, 1090, 1600, 350, 100, "人工审核 / 重跑换衣",
        "按 failed_items 决定：脸 / 衣服 / 姿势", *c_qc, title_size=22)
    arrow(d, 980, 1650, 1090, 1650, color=(190, 110, 80))
    label(d, 1000, 1622, "No", color=(180, 90, 60))
    arrow(d, 750, 1710, 750, 1745)
    label(d, 770, 1715, "Yes", color=(80, 130, 60))
    box(d, x, 1745, w, 92, "final.jpg",
        "task_<id>/final.jpg + final_qc.json + summary.json", *c_deliv)
    arrow(d, cx, 1837, cx, 1915)

    # 4 交付
    d.rectangle([60, 1880, 66, 1916], fill=c_deliv[1])
    d.text((80, 1876), "⑤ 交付", font=font(26, True), fill=(30, 30, 36))
    box(d, x, 1915, w, 92, "deliver_task", "更新 tasks.final_path", *c_deliv)
    box(d, x, 2032, w, 92, "publish_project.py",
        "NAS：成功对比图 / 人工审核", *c_deliv)
    arrow(d, cx, 2007, cx, 2032)

    # 图例与备注
    ly = 2160
    items = [
        ("准备", c_prep), ("付费生成", c_paid), ("本地换脸", c_local),
        ("QC 判定", c_qc), ("交付", c_deliv),
    ]
    lx = 310
    for name, (fill, border) in items:
        d.rounded_rectangle([lx, ly, lx + 26, ly + 20], radius=5,
                            fill=fill, outline=border, width=2)
        d.text((lx + 34, ly - 2), name, font=font(18), fill=(60, 60, 70))
        lx += 165
    d.text((310, 2200), "B-1/C 只在 face_defer=false 的旧路径保留；新批次默认跳过。",
           font=font(18), fill=(100, 100, 110))
    d.text((310, 2235), "所有付费调用走 paid_chat 台账；unknown 按 retry_unknown 重试/切模型。入口：scripts/run_batch_with_inswapper.sh",
           font=font(18), fill=(100, 100, 110))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
