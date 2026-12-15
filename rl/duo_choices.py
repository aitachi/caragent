"""Paired six-action inference on the original test orders, without tool or answer labels."""
import argparse
import json
import time
from pathlib import Path

from workflows import FIELDS, OPTIONS, STAGES, decisions

ROOT = Path(__file__).resolve().parent
ARMS = ("single", "self_check", "dual")
RULES = """按工单事实从当前步骤的三项操作中选择一项，只答0、1或2。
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

    tokenizer.padding_side="left"
    prompts = [stage+"。选项："+"，".join(f"{k}={a}" for k,a in enumerate(actions))
               for stage,actions in zip(STAGES,OPTIONS)]

    @torch.inference_mode()
    def ask(facts,arm=None,draft=None):
        texts=[]
        for q in prompts:
            sys = "你是诊断员。"+RULES
            question = facts+"\n请选择当前步骤："+q
            messages=[dict(role="system",content=sys),dict(role="user",content=question)]
            if arm:
                proposal="诊断提案："+"，".join(STAGES[k]+"="+OPTIONS[k][int(v)] for k,v in enumerate(draft))
                review="根据原始工单逐项核验，纠正错误。只回答当前步骤的正确编号。"
                if arm=="self_check":
                    messages.extend([dict(role="assistant",content=proposal),dict(role="user",content=review+q)])
                else:
                    messages=[dict(role="system",content="你是独立复核员。"+RULES),
                              dict(role="user",content=facts+"\n"+proposal+"\n"+review+q)]
            texts.append(tokenizer.apply_chat_template(messages,tokenize=False,add_generation_prompt=True))
        x=tokenizer(texts,return_tensors="pt",padding=True,add_special_tokens=False).to("cuda")
        logits=model(**x,use_cache=False,logits_to_keep=1).logits[:,-1,allowed]
        return "".join(map(str,logits.argmax(-1).tolist())),int(x.attention_mask.sum())

    def measure(row,arm):
        torch.cuda.synchronize()
        start=time.perf_counter()
        facts=evidence(row)
        draft,count=ask(facts)
        answer=draft
        if arm!="single":
            answer,extra=ask(facts,arm,draft)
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
