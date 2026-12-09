# -*- coding: utf-8 -*-
"""由 report/ 子页面构建 CarAgent 品牌的打印版 PDF（HTML→Edge 无头打印）。

备选通道：HTML→Edge 无头打印。主通道为 XeLaTeX（tex 源 caragent_*.tex），
编译须用完整干净环境（缺 LOCALAPPDATA/SystemRoot 等会在首页输出时 FATAL Windows error），
配方见 miniagent 仓 report/build_pdfs.py 头注；xelatex 跑两遍出目录。
本脚本在无法用 LaTeX 时产出内容等价的 PDF；输出 report/caragent_*.pdf。
"""
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PAGES = [
    ("index.html", "概览", "overview"),
    ("modules.html", "模块设计", "modules"),
    ("run.html", "如何运行", "run"),
    ("compare.html", "对比报告", "compare"),
    ("problems.html", "问题与解决", "problems"),
    ("interview.html", "工程问答", "interview"),
]

PRINT_CSS = """
:root{--bg:#ffffff;--panel:#f6f8fa;--line:#c8d2dc;--fg:#1f2a37;--dim:#5a6672;
--acc:#0b62a2;--ok:#1b7f4b;--warn:#b25e09;--bad:#c0392b;--codebg:#eef2f6;--thbg:#22303d}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
 font:11.5px/1.62 "Microsoft YaHei",system-ui,sans-serif}
.wrap{max-width:none;padding:0 6mm}
h1{font-size:26px;margin:0 0 4px;color:#12202e}
h2{font-size:19px;color:var(--acc);border-left:4px solid var(--acc);
 padding-left:10px;margin-top:26px;page-break-after:avoid}
h3{font-size:14.5px;color:#12202e;margin-top:18px;page-break-after:avoid}
.sub{color:var(--dim);margin-bottom:18px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;
 padding:10px 14px;margin:10px 0;page-break-inside:avoid}
table{width:100%;border-collapse:collapse;margin:10px 0;font-size:10.5px}
th,td{border:1px solid var(--line);padding:5px 7px;text-align:left;vertical-align:top}
th{background:var(--thbg);color:#fff}
td.a815{background:rgba(79,179,255,.07)}
code{background:var(--codebg);border:1px solid var(--line);border-radius:4px;
 padding:0 4px;font-family:Consolas,monospace;font-size:10.5px;color:#0b62a2}
pre{background:var(--codebg);border:1px solid var(--line);border-radius:6px;
 padding:10px;font-family:Consolas,monospace;font-size:10.5px;color:#1f2a37;
 line-height:1.5;white-space:pre-wrap;word-break:break-all;page-break-inside:avoid}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}.dim{color:var(--dim)}
.tag{display:inline-block;background:#dbe5ef;border:1px solid var(--line);
 border-radius:12px;padding:0 8px;font-size:10px;color:var(--acc);margin:1px 3px 1px 0}
.lv{display:inline-block;border-radius:4px;padding:0 6px;font-size:10px;font-weight:700;margin-left:6px}
.lv0{background:rgba(90,102,114,.12);border:1px solid var(--dim);color:var(--dim)}
.lv1{background:rgba(11,98,162,.08);border:1px solid var(--acc);color:var(--acc)}
.lv2{background:rgba(27,127,75,.08);border:1px solid var(--ok);color:var(--ok)}
.lv3{background:rgba(178,94,9,.08);border:1px solid var(--warn);color:var(--warn)}
.note{border-left:4px solid var(--warn);background:rgba(255,180,84,.08);
 padding:8px 14px;border-radius:0 8px 8px 0;margin:12px 0;page-break-inside:avoid}
.verdict{font-size:14px;font-weight:700;padding:10px 14px;border-radius:8px;margin:10px 0}
.verdict.no{background:rgba(27,127,75,.08);border:1px solid var(--ok);color:var(--ok)}
.verdict.risk{background:rgba(255,180,84,.08);border:1px solid var(--warn);color:var(--warn)}
.kg{background:var(--codebg);border:1px solid var(--line);border-radius:8px;
 padding:8px;margin:12px 0;overflow:hidden;page-break-inside:avoid}
.kg svg{display:block;margin:0 auto;max-width:100%;height:auto}
.kg .cap{color:var(--dim);font-size:10.5px;text-align:center;margin-top:4px}
section{page-break-before:always}
section:first-of-type{page-break-before:avoid}
.cover{padding:26mm 6mm 8mm}
.cover .t1{font-size:34px;font-weight:700;color:#12202e}
.cover .t2{font-size:13px;color:var(--dim);margin-top:6px;line-height:1.9}
.coverbox{border:1px solid var(--line);background:var(--panel);border-radius:8px;
 padding:10px 14px;margin-top:14px;font-size:11px}
@page{size:A4;margin:14mm 13mm}
"""

COVER = """
<div class="cover">
  <div class="t1">CarAgent 完整技术报告</div>
  <div class="t2">
    汽车维修问答 Harness 框架 · 概览 / 模块设计 / 如何运行 / 对比报告 / 问题与解决 / 工程问答<br>
    依据《Agent 模块化设计教程》(kimi-code × Hermes 对照)落地 · Python 3.10+ / 核心仅依赖 requests<br>
    基线 2026-08-15（最小完备 Coding Agent 基座）· 增补 2026-12-09（运行可控性 + 维修业务）
  </div>
  <div class="coverbox"><b>命名说明</b> — 本仓库对外名称为 <b>CarAgent</b>；内部 Python 包名沿用早期代号
  miniagent（代码目录 <code>miniagent/</code>、<code>MINIAGENT_*</code> 环境变量、
  <code>.miniagent/</code> 运行时目录），二者指同一项目。</div>
</div>
"""

ADDENDUM = """
<section id="addendum">
<h2 style="font-size:22px">增补（2026-12）：运行可控性与维修业务</h2>
<p>本报告正文记录 2026-08-15 基线（13 模块 / 57 项离线测试）。2026-12-09 起仓库演进为 CarAgent：
共用 Harness 补齐「运行可控、会话可恢复、结果可核对」八模块，维修业务新增五模块，
测试扩展至 <b>121 项全绿</b>（姊妹仓 MiniAgent 116 项）。完整架构图、流程图与模块表以
<code>README.md</code> 为准，本节只给增量速览。</p>

<h3>共用 Harness 增量（与姊妹仓 miniagent 保持同步）</h3>
<table>
<tr><th style="width:16%">模块</th><th style="width:56%">最小设计</th><th>防的事故</th></tr>
<tr><td><code>runstate.py</code></td><td>状态机 pending→running→cancelling→终态；CancelToken 协作式取消（下一步前 / 工具启动前 / 流式中三检查点；已启动操作记录结果后收尾）</td><td>超时后后台失控；取消请求与终态不分</td></tr>
<tr><td><code>results.py</code></td><td>ToolResult = <b>str 子类</b>（模型侧协议文本不变）+ 状态/错误码/可重试/可重放/产物引用</td><td>界面靠字符串前缀猜结果；不可重试也重试</td></tr>
<tr><td><code>identity.py</code></td><td>用户表→角色 ToolPolicy（默认只读+写白名单）+ 审计账本 + 会话归属校验</td><td>共享部署越权写 / 越权读他人会话</td></tr>
<tr><td><code>store.py</code></td><td>SQLite 会话/运行持久化 + request_id 幂等 + 同会话写串行 + 写操作核对队列 + 重启恢复（崩溃运行标记 interrupted）</td><td>重启丢会话；重复提交；中断写结果未知</td></tr>
<tr><td><code>telemetry.py</code></td><td>主代理 / 子代理 / 压缩摘要消耗入同一任务 token 预算；耗尽 grace 收尾；耗时分解</td><td>「一单花多少、慢在哪」说不清</td></tr>
</table>

<h3>维修业务层（CarAgent 特有）</h3>
<p><b>repair.py</b>（角色提示：回答固定四段「已知事实 / 待确认 / 建议检查 / 依据」；8 个维修工具；
五项完备性追问；安全关键词→转人工复核）· <b>workorder.py</b>（车辆档案与工单分离；
状态机 open→in_progress→pending_review→resolved→closed；<b>证实原因 + 复测经确认才结单回流案例库，
猜测不回流</b>）· <b>manuals.py</b>（按车系 / 年款 / 动力适配筛选再检索；引用带 v版本 / §章节 / (p.页码)，
同年款不同版本不混用）· <b>reportimport.py</b>（诊断仪 CSV/JSON 导入→故障码合并 + 数据流入实测，
原始附件保留）· <b>deliverables.py</b>（技师版证据链 / 车主版「已发现 / 已维修 / 仍待确认」双报告）。</p>

<h3>验证增量</h3>
<p>离线 121/121（含取消 / 身份 / 结果契约 / 流式 / 维修业务 / 调度 / 限流 / 证据核验）；
端到端覆盖完整维修走线、服务重启续聊与双用户双会话并发。Web 冒烟覆盖取消、幂等、写核对队列与审计。</p>
<h3>分布式会话与容量实测</h3>
<p>生产栈为 FastAPI ×2 + PostgreSQL 14 + Redis 6 + Celery 2×4 prefork + 独立派发器。
单事务建会话/任务/入队事件，部分唯一索引保证同会话串行，advisory lock 防重复领取，检查点跨重启恢复。
100/200/500 人各三波共 2,400 任务零错误，吞吐 29.98/31.97/32.89 单/s，500 人端到端 P99 15.113s；
16 项故障、隔离与恢复断言全过；SQLite→PG 迁移 86 会话/117 任务/317 事件。
容量使用 LoadTestLLM，真实供应商延迟需另测；外部工具副作用无 exactly-once 保证。</p>
<h3>学习评测闭环</h3>
<p>50,000 工单、200,000 条六步轨迹、57 次训练；最优 SFT 97.75%、DPO-NLL 95.21%（冻结基线 6.82%）。
840,700 条留出预测逐条重算，配对重采样 4,000 次。数据为结构化合成工单，可结单子集 30 单，不外推真实门店。</p>
</section>
"""

INTERVIEW_HEADER = """
<div class="cover" style="padding:18mm 6mm 6mm">
  <div class="t1" style="font-size:28px">工程问答 — 面试题提取 × CarAgent 实战回答</div>
  <div class="t2">DeepSeek Agent 岗三面连环追问 16 题 · 对外品牌 CarAgent（内部包名沿用 miniagent 代号）</div>
</div>
"""


def extract(fname: str) -> str:
    html = open(os.path.join(HERE, fname), encoding="utf-8").read()
    m = re.search(r'<div class="wrap">(.*)</div>\s*</body>', html, re.S)
    body = m.group(1)
    body = re.sub(r"<h1>.*?</h1>", "", body, flags=re.S)
    body = re.sub(r'<div class="sub">.*?</div>', "", body, flags=re.S)
    body = re.sub(r'<nav class="tabs">.*?</nav>', "", body, flags=re.S)
    return body.strip()


def rebrand(html: str) -> str:
    html = html.replace("AGENT815_", "MINIAGENT_")
    html = html.replace("815agent", "CarAgent")
    html = html.replace("CarAgent:latest", "miniagent:latest")  # docker 镜像名对齐现行 README
    return html


def page(title: str, inner: str) -> str:
    return (f'<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">'
            f"<title>{title}</title><style>{PRINT_CSS}</style></head>"
            f'<body><div class="wrap">{inner}</div></body></html>')


def to_pdf(html_path: str, pdf_path: str) -> None:
    edge = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    url = "file:///" + html_path.replace("\\", "/")
    cmd = [edge, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
           "--virtual-time-budget=15000", f"--print-to-pdf={pdf_path}", url]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    ok = os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 10000
    print(("OK  " if ok else "FAIL"), pdf_path, os.path.getsize(pdf_path) if ok else r.returncode)


def main() -> None:
    # 完整报告
    sections = []
    for fname, title, anchor in PAGES:
        sections.append(f'<section id="{anchor}"><h2 style="font-size:22px">{title}</h2>'
                        + rebrand(extract(fname)) + "</section>")
    full_html = page("CarAgent 完整技术报告",
                     COVER + "".join(sections) + ADDENDUM)
    fh = os.path.join(HERE, "_print_full.html")
    open(fh, "w", encoding="utf-8").write(full_html)
    to_pdf(fh, os.path.join(HERE, "caragent_report_full.pdf"))

    # 工程问答独立版
    int_html = page("CarAgent 工程问答",
                    INTERVIEW_HEADER + '<section id="qa">'
                    + rebrand(extract("interview.html")) + "</section>")
    ih = os.path.join(HERE, "_print_interview.html")
    open(ih, "w", encoding="utf-8").write(int_html)
    to_pdf(ih, os.path.join(HERE, "caragent_interview.pdf"))


if __name__ == "__main__":
    main()
