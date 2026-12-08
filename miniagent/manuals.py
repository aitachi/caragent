"""维修资料检索、适配与引用（C03）。

手册库 = 一组 JSON 文档（默认扫描 <workdir>/manuals/ 与随仓 docs/manuals/）。
每份手册声明适配范围（车系 series / 年款 years / 动力 powertrains）与
版本，正文按章节存放；检索两段式：

1) 适配筛选：按 车型（含车系名）、年款、动力配置过滤——同车系不同年款
   只保留适配版本（验收：错误年款的手册被排除，绝不混入引用）；
2) 关键词评分：query 词在章节 text/keywords 中命中计分，按分排序。

引用格式固定携带版本与定位：`《标题》 v版本 §章节 标题 (p.页码)`，
模型回答必须带回引用，读者能回到原文。
"""
from __future__ import annotations

import json
import os
import re

_PKG_MANUALS = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "docs", "manuals")


class ManualLibrary:
    def __init__(self, extra_dirs: list[str] | None = None,
                 workdir: str | None = None):
        dirs = []
        if workdir:
            dirs.append(os.path.join(workdir, "manuals"))
        dirs.append(_PKG_MANUALS)
        for d in extra_dirs or []:
            if d and d not in dirs:
                dirs.append(d)
        self.dirs = dirs

    # ---- 载入 ----

    def load(self) -> list[dict]:
        docs: list[dict] = []
        seen: set[str] = set()
        for d in self.dirs:
            if not os.path.isdir(d):
                continue
            for fn in sorted(os.listdir(d)):
                if not fn.endswith(".json"):
                    continue
                path = os.path.join(d, fn)
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        doc = json.load(f)
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(doc, dict) or not doc.get("doc_id"):
                    continue
                if doc["doc_id"] in seen:
                    continue   # workdir 手册优先于随仓示例
                doc.setdefault("sections", [])
                docs.append(doc)
                seen.add(doc["doc_id"])
        return docs

    # ---- 适配筛选 ----

    @staticmethod
    def _matches(doc: dict, model: str | None, year: int | None,
                 powertrain: str | None) -> bool:
        model = (model or "").strip()
        powertrain = (powertrain or "").strip()
        series = str(doc.get("series") or "").strip()
        if model and series and series.lower() not in model.lower():
            return False
        years = doc.get("years") or []
        if year is not None and years and int(year) not in [int(y) for y in years]:
            return False
        pts = [str(p).lower() for p in (doc.get("powertrains") or [])]
        if powertrain and pts and powertrain.lower() not in pts:
            return False
        return True

    # ---- 检索 ----

    def search(self, query: str, model: str | None = None,
               year: int | None = None, powertrain: str | None = None,
               limit: int = 5) -> list[dict]:
        """返回 [{citation, doc_id, version, chapter, page, score, excerpt}]。"""
        terms = [t for t in re.split(r"[\s,，、;；]+", str(query or "").strip())
                 if len(t) >= 1]
        results: list[dict] = []
        for doc in self.load():
            if not self._matches(doc, model, year, powertrain):
                continue
            for sec in doc["sections"]:
                text = str(sec.get("text") or "")
                kws = [str(k) for k in (sec.get("keywords") or [])]
                score = 0
                for t in terms:
                    tl = t.lower()
                    if tl in str(sec.get("title") or "").lower():
                        score += 3
                    if any(tl in k.lower() for k in kws):
                        score += 2
                    score += text.lower().count(tl)
                if score <= 0:
                    continue
                citation = (f"《{doc.get('title', '')}》 v{doc.get('version', '')}"
                            f" §{sec.get('chapter', '')} {sec.get('title', '')}"
                            f" (p.{sec.get('page', '')})")
                results.append({
                    "citation": citation,
                    "doc_id": doc["doc_id"],
                    "version": doc.get("version", ""),
                    "chapter": sec.get("chapter", ""),
                    "page": sec.get("page", ""),
                    "score": score,
                    "excerpt": text[:400],
                })
        results.sort(key=lambda r: (-r["score"], r["citation"]))
        return results[:limit]

    def citations(self, results: list[dict]) -> list[str]:
        return [r["citation"] for r in results]
