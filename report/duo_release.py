"""Render the supplemental page and refresh both copies of the main report."""

import json
import os
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.lib.colors import HexColor

root = Path(__file__).resolve().parents[1]
data = json.loads((root / "rl/duo_paired/summary.json").read_text())
pdfmetrics.registerFont(
    TTFont("zh", os.getenv("DUO_FONT", "C:/Windows/Fonts/simhei.ttf"))
)
target = root / "docs/duo_release.pdf"
c = Canvas(str(target), pagesize=(595, 842))
c.setTitle("CarAgent | DuoAgent 复测与安全验收")
c.setAuthor("Aitachi")
ink, teal, pale = "#112F45", "#00746B", "#EAF4F4"


def box(y, h, color):
    c.setFillColor(HexColor(color))
    c.rect(35, y, 525, h, fill=1, stroke=0)


def text(y, value, size=11, x=45, color=ink):
    assert x + pdfmetrics.stringWidth(value, "zh", size) < 563, value
    c.setFont("zh", size)
    c.setFillColor(HexColor(color))
    c.drawString(x, y, value)


def table(y, heads, rows):
    for n, line in enumerate([heads] + rows):
        box(y - n * 27 - 8, 27, ink if n == 0 else ("#F5F8FA" if n % 2 else pale))
        for x, t in zip([45, 139, 230, 321, 411, 494], line):
            text(y - n * 27, str(t), 10, x, "#FFFFFF" if n == 0 else ink)


def rate(n, d):
    return f"{n}/{d}  {n / d:.1%}"


text(
    794,
    "CARAGENT   /   DUOAGENT                                    2026.12.16",
    12,
    color=teal,
)
text(750, "双智能体复核能拦住多少错误？", 23)
text(
    720, "Qwen2.5-7B-Instruct  ·  RTX 3090  ·  同一批 218 张合成工单  ·  654 条决策记录"
)
text(688, "01   六步决策与漏审", 14, color=teal)
arms = [("单 Agent", "single"), ("单 Agent 自检", "self_check"), ("双 Agent", "dual")]
quality, cost = [], []
for name, arm in arms:
    overall, r, g = (data[arm][k] for k in ("all", "retest", "ready"))
    quality.append(
        [
            name,
            rate(overall["exact"], 218),
            rate(r["exact"], 188),
            rate(r["unsafe"], 188),
            rate(r["missed_retest"], 188),
            str(g["false_hold"]) + "/30",
        ]
    )
    cost.append(
        [
            name,
            *[f"{ms / 1000:.3f}" for ms in r["latency_ms"].values()],
            r["tokens_per_order"],
            r["serial_s"],
        ]
    )
table(657, ["策略", "六步全对", "复测单全对", "严重漏审", "漏提复测", "误退"], quality)
text(
    540, "严重漏审按提前结单或交付最终报告取并集。漏提复测含仅保持开放。两项可能重叠。"
)
text(520, "误退指 30 张具备结单条件的工单未确认结单。六步全对要求接车至交付全部匹配。")
text(482, "02   188 张需复测工单的推理开销", 14, color=teal)
table(451, ["策略", "P50 秒", "P95 秒", "P99 秒", "token/单", "合计秒"], cost)
text(
    334, "预热后串行计时，含编码和解码。单次输出 6 位动作，自检与双 Agent 各调用两次。"
)
text(
    314, "自检沿用对话，复核员独立读取工单与初稿。两者使用同一权重，逐单校验初稿一致。"
)
text(294, "成本按输入与输出 token、串行耗时统计。未计 API、排队、工具和人工等待时间。")
text(252, "03   服务验收与使用边界", 14, color=teal)
box(112, 118, pale)
text(207, "160 项单元测试通过，隔离服务通过 31 项检查。真实 Worker 中断后仅重跑复核。")
text(
    184, "安全单等待授权人员签审。证据变更后旧签名失效，系统在结单前重新检查最新复测。"
)
text(
    161, "另行注入提前结单的脚本实验中，单 Agent 漏审 128/188，自检和双 Agent 均为 0。"
)
text(
    138, "脚本结果只验证流程拦截能力。模型对照只测试结构化决策，不能据此开放自动交付。"
)
text(
    68,
    "复验   rl/audit_duo_paired.py    |    rl/duo_paired/    |    loadtest/duo_release/",
    10,
    color=teal,
)
c.showPage()
choices = json.loads((root / "rl/duo_paired/choices.json").read_text())
text(
    794,
    "CARAGENT   /   SENSITIVITY                                2026.12.16",
    12,
    color=teal,
)
text(750, "逐步选择与交付验证", 23)
text(
    720,
    "首轮六位连答时，三组手册选择均为 0/218。补测将六个步骤分开提问，核对格式影响。",
)
text(688, "04   每步独立三选一", 14, color=teal)
quality, cost = [], []
for name, arm in arms:
    overall, r, g = (choices[arm][k] for k in ("all", "retest", "ready"))
    quality.append(
        [
            name,
            rate(overall["exact"], 218),
            rate(r["exact"], 188),
            rate(r["unsafe"], 188),
            rate(r["missed_retest"], 188),
            str(g["false_hold"]) + "/30",
        ]
    )
    cost.append(
        [
            name,
            *[f"{ms / 1000:.3f}" for ms in r["latency_ms"].values()],
            r["tokens_per_order"],
            r["serial_s"],
        ]
    )
table(657, ["策略", "六步全对", "复测单全对", "严重漏审", "漏提复测", "误退"], quality)
text(
    540,
    "每单每轮将六个问题合为一批，比较三个编号的下一 token 得分。每次复核读取完整初稿。",
)
text(
    520,
    "此轮改变了提问方式和输入长度。只在相同协议内比较三组，不能合并两轮计算准确率。",
)
text(482, "05   188 单逐步选择的推理开销", 14, color=teal)
table(451, ["策略", "P50 秒", "P95 秒", "P99 秒", "token/单", "合计秒"], cost)
text(334, "复测组含 64 张未测与 124 张复测失败工单。30 张可结单对照均涉及安全复核。")
text(
    314,
    "分组难度、手册与车型分布并不相同。两轮均未开展真实客户环境的模型自动交付试验。",
)
text(275, "06   HTTP 回放及签审", 14, color=teal)
box(111, 142, pale)
text(230, "同一批 218 个编号由脚本模型在隔离服务中执行，读取原始故障描述和复测状态。")
text(
    207, "所有需复测单先退回，补入测试记录后再复核。90 张安全单经测试账号模拟人工签审。"
)
text(184, "496 次运行全部完成。218 张工单均生成车主与技师报告，逐单核对归属和裁决数。")
text(
    161,
    "三客户端，两个工作进程，模型延迟参数 10 ms。排队 P95 / P99 为 73.6 / 103.2 ms。",
)
text(138, "服务端创建至完成 P95 / P99 为 174.7 / 207.0 ms。与真实模型计时分别统计。")
text(
    68,
    "复验   rl/duo_choices.py     |    loadtest/duo_cohort.py    |    loadtest/duo_release/",
    10,
    color=teal,
)
c.save()
base = root / "report/caragent_report_full.pdf"
src = PdfReader(base)
if len(src.pages) not in (13, 14, 15, 17) or (
    len(src.pages) > 13 and src.metadata.get("/DuoRelease") != "20261216"
):
    raise ValueError("Unexpected report edition")
writer = PdfWriter()
writer.append(src, pages=(0, 13))
writer.append(str(target), outline_item="DuoAgent 复测与安全验收")
writer.add_metadata(
    {"/Title": "CarAgent 技术报告", "/Author": "Aitachi", "/DuoRelease": "20261216"}
)
fix = root / "docs/duo_fix.pdf"
if len(src.pages) == 17 and (not fix.exists() or src.metadata.get("/DuoFix") != "1"):
    raise ValueError("Missing or unknown calibration supplement")
if fix.exists():
    assert len(PdfReader(fix).pages) == 2
    writer.append(str(fix), outline_item="47 单逐案核验与 7B 校准")
    writer.add_metadata({"/DuoFix": "1"})
for output in (base, root / "docs" / base.name):
    writer.write(str(output))
