"""Generate and validate a small, source-grounded CarAgent preference-data pilot."""
import concurrent.futures
import json
import os
from pathlib import Path
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
MODEL = "qwen-plus"


def generate(key, doc, section):
    source = {"doc_id": doc["doc_id"], "page": section["page"], "excerpt": section["text"]}
    instruction = (
        "根据给定的虚构教学手册写一条汽车售后资料核对训练样本。不要编造检测结果。"
        "问题应给出车型年款；两条回答围绕同一问题。优回答引用适用资料并指出待核实信息，"
        "差回答只缺少资料引用或待核实项，避免错误操作指令。"
        "输出 JSON 对象，字段 prompt, chosen, rejected, evidence_quote, preference_reason 均为字符串。"
        "evidence_quote 必须是原文连续摘录。"
    )
    body = {"model": MODEL, "messages": [{"role": "user", "content": instruction +
            json.dumps({**source, "series": doc["series"], "years": doc["years"]}, ensure_ascii=False)}],
            "response_format": {"type": "json_object"}, "max_tokens": 1200}
    req = urllib.request.Request(URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + key})
    with urllib.request.urlopen(req, timeout=90) as response:
        completion = json.load(response)
    choice = completion["choices"][0]
    row = json.loads(choice["message"]["content"])
    fields = ("prompt", "chosen", "rejected", "evidence_quote", "preference_reason")
    if choice["finish_reason"] != "stop" or not all(
            isinstance(row.get(k), str) and row[k].strip() for k in fields):
        raise ValueError("Incomplete generation")
    if row["evidence_quote"] not in source["excerpt"] or row["chosen"].strip() == row["rejected"].strip():
        raise ValueError("Invalid evidence or identical candidates")
    return {**{k: row[k] for k in fields}, "source": source, "model": completion["model"],
            "completion_id": completion["id"], "label_origin": "generator_proposed"}


def main():
    sources = [(d, s) for p in sorted((ROOT / "docs/manuals").glob("*.json"))
               for d in [json.loads(p.read_text(encoding="utf8"))] for s in d["sections"]]
    keys = [os.environ[f"CARAGENT_QWEN_KEY_{i}"] for i in range(1, 5)]
    if len(set(keys)) != 4:
        raise ValueError("Expected four distinct credentials")
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(generate, key, *sources[i]) for i, key in enumerate(keys)]
        rows = [job.result() for job in jobs]
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    main()
