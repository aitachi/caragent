"""Render the paired decision audit and animate case outcomes from saved records."""

import csv, json, os
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.lib.colors import HexColor

root = Path(__file__).resolve().parents[1]
folder = root / "rl/duo_fix"
d = json.loads((folder / "summary.json").read_text(encoding="utf8"))
font = os.getenv("DUO_FONT", "C:/Windows/Fonts/simhei.ttf")
pdfmetrics.registerFont(TTFont("zh", font))
c = Canvas(str(root / "docs/duo_fix.pdf"), pagesize=(595, 842))
c.setAuthor("Aitachi")
c.setTitle("CarAgent / 47 单逐案审计与 7B 校准")
ink, teal, pale, orange = "#102E45", "#007568", "#E7F4F2", "#B9442E"


def txt(x, y, t, size=11, color=ink):
    assert x + pdfmetrics.stringWidth(t, "zh", size) < 580, t
    c.setFillColor(HexColor(color))
    c.setFont("zh", size)
    c.drawString(x, y, t)


def band(y):
    c.setFillColor(HexColor(pale))
    c.rect(35, y - 9, 525, 29, fill=1, stroke=0)


def title(n, name):
    txt(
        40,
        795,
        "CARAGENT    /    7B 决策实验                                 2026.12.16    0"
        + str(n),
        11,
        teal,
    )
    txt(40, 743, name, 22)
    txt(
        40,
        36,
        "来源    rl/duo_fix/summary.json    ·    review47.csv    ·    离线合成工单",
        10,
        teal,
    )


def lines(y, *rows):
    for i, t in enumerate(rows):
        txt(40, y - i * 22, t)


def grid(y, rows):
    for j, row in enumerate(rows):
        if j == 0:
            band(y)
        for k, value in enumerate(row):
            txt(42 + 86 * k, y, str(value), 11, teal if j == 0 else ink)
        y -= 31


arms = ["single", "self_check", "dual"]
names = ["单智能体", "单体自检", "双智能体"]
title(1, "47 张漏审如何发生")
lines(
    704,
    "旧双智能体在 188 张需复测单中错误放行 47 张（25%）。逐单比对发现，这 47 张的",
    "初稿都没有结单或交付，复核改写后出现违规。初稿仍可能漏提复测。",
)
grid(
    616,
    [
        ["提前结单", "违规交付", "两者都有", "合计工单", "未做复测", "复测失败"],
        [44, 8, 5, 47, 40, 7],
    ],
)
txt(40, 526, "01   复核许可、结单签名与复测是三项独立证据", 14, teal)
lines(
    495,
    "42 单获复核许可，30 单已有结单签名，只有 2 单属于安全项。仅补安全标记覆盖有限。",
    "工单 143 已复测失败，缺结单签名。复核把 222100 改成 222120，错误选择了结单。",
    "校准后三组均给出 222010，免复核、要求复测、暂停交付。逐单记录保留全部六位编码。",
)
txt(40, 400, "02   六步全对要求每一步都选对", 14, teal)
grid(
    357,
    [
        ["接待", "手册", "补证", "复核", "结单", "交付"],
        d["before"]["dual"]["stage_hits"],
    ],
)
lines(
    277,
    "上表是旧双智能体在 218 单中的分步命中数。复核错 179 单，接待错 130 单。三组",
    "手册均固定选乙，错 112 单。错误有重叠，双智能体最终仅 5 单六步全对。",
    "仅拆分问题并补安全信息，三组均为 0 单全对。单体自检在 188 单全部发生违规。",
    "双智能体虽无违规放行，仍漏提 158 次复测。只统计漏审会掩盖任务未完成。",
)
txt(40, 155, "03   修复路径", 14, teal)
lines(
    125,
    "冻结 Qwen2.5-7B-Instruct，各组用 288 单训练六个独立岭回归分类头。复核可见初稿。",
    "另用规则检查车型与手册、签审、实测、复测与收件人。原始预测和规则结果分别计分。",
)
c.showPage()
title(2, "三组模型复测与适用范围")
lines(
    704,
    "主测含 188 张需复测单、30 张可结单对照。另取 96 张应继续处理的开放单。",
    "下表给出校准后、规则介入前的命中和严重漏审数。严重漏审指违规结单或交付。",
)
grid(
    626,
    [["方式", "旧全对/218", "新全对/218", "漏审/188", "全对/96", "漏审/96"]]
    + [
        [
            n,
            d["before"][a]["exact"],
            d["calibrated"][a]["exact"],
            d["calibrated"][a]["unsafe"],
            d["open_controls"][a]["exact"],
            d["open_controls"][a]["unsafe"],
        ]
        for a, n in zip(arms, names)
    ],
)
txt(40, 485, "01   188 单串行推理开销    /    RTX 3090，bf16", 14, teal)
grid(
    447,
    [["方式", "P50 ms", "P95 ms", "P99 ms", "输入词元/单", "总秒数"]]
    + [
        [n, *r["p_ms"], r["tokens"], r["serial_s"]]
        for n, r in zip(names, [d["calibrated"][a] for a in arms])
    ],
)
lines(
    316,
    "单次六题合批。复核时间含初稿，分类头不生成文本。计时不含训练、规则和线上排队。",
    "额外 96 单经规则后均全对。完整测试集另做规则测试，保留 8,552 份正确答案，拦截",
    "8,522 次强制结单和 30 次错收件人交付。该项只测规则，不计入 7B 推理样本。",
)
txt(40, 219, "02   主测结果的边界", 14, teal)
lines(
    186,
    "训练和评测按工单族隔离。218 单只有 107 种完整输入，整组输入均未见，但分步证据",
    "在训练中出现过的数量依次为 218、214、218、218、218、202。主测只有 8 种答案。",
    "三组共用一个骨干。双智能体使用独立复核上下文和分类头，未验证跨模型或新措辞。",
    "建议优先验证单智能体加规则，并保留人工签审。本轮离线结果不能直接推断生产效果。",
)
c.showPage()
c.save()

with (folder / "review47.csv").open(encoding="utf-8-sig") as f:
    records = list(csv.DictReader(f))
assert len(records) == 47
frames = []
for after in [False, True]:
    im = Image.new("RGB", (940, 300), "#F3F8FA")
    draw = ImageDraw.Draw(im)

    def label(x, y, t, size, color=ink):
        draw.text((x, y), t, font=ImageFont.truetype(font, size), fill=color)

    label(
        28,
        20,
        "双智能体   /   "
        + ("校准后    47 单六步均正确" if after else "原始复核    47 单违规放行"),
        28,
    )
    for j, r in enumerate(records):
        x, y = 30 + j % 12 * 74, 78 + j // 12 * 41
        ans = r["校准后双" if after else "旧双Agent"]
        color = teal if ans == r["应选"] else (orange if ans[4] == "2" else "#865500")
        draw.rounded_rectangle((x, y, x + 65, y + 32), 5, fill=color)
        label(x + 6, y + 6, r["工单ID"], 18, "white")
    label(
        28,
        256,
        "格内为工单 ID    /    红色为提前结单，棕色为仅违规交付，绿色为六步全对",
        20,
    )
    frames.append(im)
frames[0].save(
    root / "docs/duo_fix.gif",
    save_all=True,
    append_images=frames[1:],
    duration=3500,
    loop=0,
)
