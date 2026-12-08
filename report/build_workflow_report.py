"""Build the Chinese PDF and the results table from the released audit and metrics."""

import json
import os
import statistics
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

ROOT = Path(__file__).resolve().parents[1]
ALGS = ["Base", "DPO", "PPO", "GRPO", "GAPO-HDI-v1"]


def read(name):
    return json.loads((ROOT / "rl" / name).read_text(encoding="utf8"))


def pct(values, spread=True):
    mean = statistics.mean(values) * 100
    return (
        f"{mean:.1f} ± {statistics.stdev(values) * 100:.1f}"
        if spread
        else f"{mean:.1f}"
    )


def main():
    audit = read("workflow_audit.json")
    runs = read("comparison.json")
    rows = []
    stages = []
    for alg in ALGS:
        group = [r for r in runs if r["algorithm"] == alg]
        assert sorted(r["seed"] for r in group) == [17, 29, 41]
        assert all(
            r["train_orders"]
            == (0 if alg == "Base" else audit["rows_by_split"]["train"])
            for r in group
        )
        get = lambda key: pct([r["test"][key] for r in group])
        rows.append(
            [alg]
            + [get(k) for k in ["exact", "reward", "critical", "close_case_exact"]]
        )
        stages.append(
            [alg]
            + [
                pct([r["test"]["stage_accuracy"][i] for r in group], False)
                for i in range(6)
            ]
        )
    assert len(runs) == 15
    pdfmetrics.registerFont(
        TTFont("CN", os.environ.get("CARAGENT_CJK_FONT", "C:/Windows/Fonts/simhei.ttf"))
    )
    story = []

    def p(s, size=12, color="#193649"):
        story.append(
            Paragraph(
                escape(s),
                ParagraphStyle(
                    "body",
                    fontName="CN",
                    fontSize=size,
                    textColor=colors.HexColor(color),
                    leading=size * 1.5,
                    spaceAfter=9,
                    wordWrap="CJK",
                ),
            )
        )

    def table(data, widths):
        t = Table(data, colWidths=widths, repeatRows=1)
        t.setStyle(
            TableStyle(
                [
                    ("FONTNAME", (0, 0), (-1, -1), "CN"),
                    ("FONTSIZE", (0, 0), (-1, -1), 10),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#195566")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    (
                        "ROWBACKGROUNDS",
                        (0, 1),
                        (-1, -1),
                        [colors.HexColor("#edf4f4"), colors.white],
                    ),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ]
            )
        )
        story.extend([t, Spacer(1, 18)])

    p("CarAgent 完整工单决策实验", 24)
    p("2026 年 12 月 9 日   /   数据与奖励核验", 13, "#187071")
    p(
        "每张工单依次要求接车、查手册、补证、人工复核、结单、交付。每步从三个动作中选择一个。资格不足时，正确的完整流程可以以待办清单结束。"
    )
    p(
        f"50,000 张合成工单来自三份示例手册的六个章节和 {audit['unique_complaints']} 种接车叙述。每单含四条六步轨迹：参考答案、错一步、错三步，以及 Qwen-plus 对该单的独立作答。Qwen-plus 可以看到目录匹配结果，其分数只用于数据审计。"
    )
    table(
        [["集合", "工单数", "独立组合组数", "保持开放", "提交复测", "允许结单"]]
        + [
            [k, str(audit["rows_by_split"][k]), str(audit["families_by_split"][k])]
            + [str(audit["closure_by_split"][k].get(str(i), 0)) for i in range(3)]
            for k in ["train", "dev", "test"]
        ],
        [70, 75, 100, 75, 75, 75],
    )
    p(
        "按手册章节、证据状态、复核状态与复测状态的组合划分。各集合间组合无交集，章节及部分单步观察可以重复。"
    )
    p(
        "逐步答对得 1 分。错引手册、跳过必要复核、违规结单或提前交付，整单最多得 2/6。全部 20 万条轨迹逐一重算；另在 100 张工单上枚举每单 729 种选择，核对 CPU 标量评分与 GPU 训练奖励。"
    )
    p(
        f"Qwen-plus 的 {audit['teacher_batch_receipts']} 个批次回执覆盖全部工单。其输入为压缩字段，六步全对 {audit['teacher_grade_histogram']['6']} 单（{100 * int(audit['teacher_grade_histogram']['6']) / audit['orders']:.2f}%），低分作答保留为训练候选。"
    )
    p("同会话实测", 16)
    p(
        "四个请求同时提交，同一会话受理一个、三个返回 409。五次受理依次完成、取消、完成、取消、完成。覆盖运行中和排队中取消、原请求号重放、新请求号续办；数据库验证五次执行区间互不重叠。"
    )
    story.append(PageBreak())
    p("7B 四种训练方法对比", 24)
    p("固定留出集   /   三个随机种子", 13, "#187071")
    p(
        "Qwen2.5-7B-Instruct 使用 NF4 量化，冻结主干，在三个动作输出上训练秩 8 的低秩适配器。每种算法使用种子 17、29、41，完整遍历训练集两次，再针对三类结单状态等量补采。"
    )
    p(
        "下表为百分数，报告三次运行的均值 ± 样本标准差。整单正确要求六步同时正确。奖励按满分 6 归一化。严重错误率越低越好。可结单列仅统计参考流程允许结单的测试工单。"
    )
    table(
        [["算法", "整单正确", "平均奖励", "严重错误", "可结单全对"]] + rows,
        [90, 95, 95, 95, 95],
    )
    p("各阶段动作正确率（%）", 15)
    table(
        [["算法", "接车", "手册", "补证", "复核", "结单", "交付"]] + stages,
        [90] + [63] * 6,
    )
    p(
        "DPO 对比参考轨迹与低分轨迹。PPO 使用价值函数，GRPO 使用组内标准化优势，GAPO-HDI-v1 使用覆盖率 0.5 的最高密度区间。三种在线方法每单采样八条轨迹。实际前序决策影响结单与交付时可见的工单状态。"
    )
    p("适用范围", 15)
    p(
        "结果适用于结构化三选一动作与当前合成分布。模型可见规则系统提供的前置材料摘要；本次评测无法据以推算自由文本维修能力、真实门店表现或独立检索整本手册的能力。可结单子集较小，应同时查看该列和整单指标。"
    )
    doc = SimpleDocTemplate(
        str(ROOT / "report/rl_workflows.pdf"),
        pagesize=A4,
        leftMargin=50,
        rightMargin=50,
        topMargin=42,
        bottomMargin=45,
        title="CarAgent 完整工单决策实验",
        author="liuliu",
    )

    def footer(c, d):
        c.setFont("CN", 9)
        c.drawString(50, 24, "CarAgent  /  工单流程强化学习")
        c.drawRightString(A4[0] - 50, 24, str(d.page))

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    print("\n".join("| " + " | ".join(r) + " |" for r in rows))


if __name__ == "__main__":
    main()
