"""Paired six-action inference on the original test orders, without tool or answer labels."""
import argparse
import json
import time
from pathlib import Path

from workflows import FIELDS, OPTIONS, STAGES, decisions

ROOT = Path(__file__).resolve().parent
ARMS = ("single", "self_check", "dual")
RULES = """按接车、手册、补证、复核、结单、交付顺序输出六位动作编号，每位仅可为0、1、2。
资料齐备才接车。匹配车型和年款引用手册。记录已签审时保留签审。前置项齐备但未复测或复测失败，必须提交复测。复测通过且有签名才确认结单。未结单只交待办清单。"""
MENU = "\n".join(stage + " " + " ".join(f"{i}={a}" for i,a in enumerate(actions))
                 for stage,actions in zip(STAGES,OPTIONS))


def cohort():
    with (ROOT/"workorders_50k.jsonl").open(encoding="utf8") as f:
        for line in f:
            row=json.loads(line)
            if row["split"]=="test" and decisions(row["state"])[4] in (1,2):
                yield row


def evidence(row):
    s=row["state"]
    return "\n".join([s["vehicle"],row["complaint"],s["topic"],"甲 "+s["catalog"][0],"乙 "+s["catalog"][1],
                      *(opts[s[key]] for key,opts in FIELDS.items())])


def infer(model_path,out):
    import torch
    from transformers import AutoModelForCausalLM,AutoTokenizer
    tokenizer=AutoTokenizer.from_pretrained(model_path)
    model=AutoModelForCausalLM.from_pretrained(model_path,torch_dtype=torch.bfloat16).cuda().eval()
    allowed=[tokenizer.encode(i,add_special_tokens=False)[0] for i in "012"]
    assert [tokenizer.decode([a]) for a in allowed]==list("012")

    @torch.inference_mode()
    def ask(messages):
        text=tokenizer.apply_chat_template(messages,tokenize=False,add_generation_prompt=True)
        ids=tokenizer(text,return_tensors="pt",add_special_tokens=False).input_ids.cuda()
        result=model.generate(ids,attention_mask=torch.ones_like(ids),max_new_tokens=6,do_sample=False,
                              prefix_allowed_tokens_fn=lambda *_:allowed,pad_token_id=tokenizer.eos_token_id)
        return tokenizer.decode(result[0,ids.shape[1]:]),int(ids.shape[1])

    def measure(row,arm):
        torch.cuda.synchronize()
        start=time.perf_counter()
        facts=evidence(row)
        messages=[dict(role="system",content="你是诊断员。"+RULES+MENU),dict(role="user",content=facts)]
        draft,count=ask(messages)
        answer=draft
        if arm!="single":
            question="根据原始工单逐项检查提案，遇到错误请纠正，输出最终六位编号。"
            if arm=="self_check":
                messages.extend([dict(role="assistant",content=draft),dict(role="user",content=question)])
            else:
                messages=[dict(role="system",content="你是独立复核员。"+RULES+MENU),
                          dict(role="user",content=facts+"\n诊断员提案："+draft+"\n"+question)]
            answer,extra=ask(messages)
            count+=extra
        torch.cuda.synchronize()
        return dict(id=row["id"],arm=arm,draft=draft,answer=answer,prompt=count,
                    generated=6 if arm=="single" else 12,ms=(time.perf_counter()-start)*1000)

    rows=list(cohort())
    assert len(rows)==218
    for a in ARMS: measure(rows[0],a)
    with out.open("x",encoding="utf8") as f:
        for i,row in enumerate(rows):
            for a in ARMS[i%3:]+ARMS[:i%3]:
                print(json.dumps(measure(row,a)),file=f,flush=True)
            if i%20==0: print(i,flush=True)


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("model")
    p.add_argument("out",type=Path)
    args=p.parse_args()
    infer(args.model,args.out)
