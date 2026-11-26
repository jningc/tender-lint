"""对照 YAML 之前的原始废标抽取（只要条件原文 + 回链页码）。

两种模式：
  - retrieve：纯检索 top-k → 抽条件
  - scan_matchback_hint：全扫 + B2 提示词 → 抽条件 → match_back

不读 company.yaml，不给 verdict。不看题集。

用法：
  python eval/experiments/raw_feibiao_pre_company.py --mode retrieve
  python eval/experiments/raw_feibiao_pre_company.py --mode scan_matchback_hint
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from pydantic import BaseModel, Field  # noqa: E402

from tender.llm import get_llm  # noqa: E402
from tender.stages.parse_stage import run as parse_run  # noqa: E402
from tender.workflow import (  # noqa: E402
    _FEIBIAO_HINT_QUERY,
    _drop_contract_bond_rows,
    _match_back,
    _pack_for_scan,
    _topk,
)

TYPES = ["invite", "notice", "qualify", "score", "demand"]
DOCS = ["beijing_road", "chongzuo_green", "wenling_video"]


class CondResult(BaseModel):
    conditions: list[str] = Field(
        default_factory=list,
        description="会导致投标无效、被否决、资格不合格的条件原文；或最高限价/保证金/有效期等必知情取值结论（逐字摘录）",
    )


PROMPT_SCAN = """你是招标文件核对员。下面是同一份招标文件的第 {p0}–{p1} 页原文（已按条款切好）。

只抽会导致投标无效/否决/资格不合格的条件，以及必须知情的取值结论。

要求：
1. 逐字摘录原文，不要改写、不要总结；不要编页码
2. 操作说明、纯定义、纯履约期约束不要抽
3. 履约保证金 / 质量保证金 / 质保金是合同约束，不要抽（含「不收取」）
4. 下列原文出现则必须抽：资格/资质/人员任命；最高限价/预算/超过即无效；
   投标有效期不足即无效；投标保证金（含「本项目不收取」；勿与履约保证金混淆）；
   解密时限相关否决
5. 一条一个门槛：资质与总监任命、保证金与限价等不要合成一条；
   原文（1）（2）并列时拆成多条，每条只含一个可独立对照的条件
6. 没有就返回空数组；同一门槛只输出一次
"""

PROMPT_RETRIEVE = """你是招标文件核对员。下面是检索到的招标文件片段。

只抽会导致投标无效/否决/资格不合格的条件，以及必须知情的取值结论。

要求：逐字摘录原文，不要改写；不要编页码；一条只输出一次；没有则空数组。
"""


def _invoke(prompt: str) -> list[str]:
    llm = get_llm().with_structured_output(CondResult, method="function_calling")
    try:
        res = llm.invoke(prompt)
        return list((res or CondResult()).conditions or [])
    except Exception as e:  # noqa: BLE001
        print(f"    ! LLM 失败: {e}", flush=True)
        return []


def _link(conds: list[str], pack: list[dict]) -> list[dict]:
    out = []
    for c in conds:
        hit = _match_back(c, pack)
        out.append({
            "condition": c,
            "page": (hit or {}).get("page") if isinstance(hit, dict) else None,
            "number": (hit or {}).get("number") if isinstance(hit, dict) else None,
            "clause_id": (hit or {}).get("clause_id") if isinstance(hit, dict) else None,
            "matched": hit is not None,
            "ref_text": ((hit or {}).get("text") or "")[:160] if isinstance(hit, dict) else "",
        })
    return out


def run_retrieve(index) -> list[dict]:
    hits = index.search(_FEIBIAO_HINT_QUERY, TYPES, k=_topk(8))
    blob = "\n\n".join(
        f"[p{h.get('page')}] [{h.get('number') or ''}] {h.get('text') or ''}" for h in hits
    )
    prompt = PROMPT_RETRIEVE + "\n\n参考资料：\n" + blob
    conds = _invoke(prompt)
    return _link(conds, hits)


def run_scan_hint(index) -> list[dict]:
    packs = _pack_for_scan(index, TYPES)
    rows: list[dict] = []
    seen = set()
    for i, pack in enumerate(packs, 1):
        text = "\n\n".join(
            f"[{c.get('number') or '无编号'}] {c.get('text') or ''}" for c in pack
        )
        prompt = PROMPT_SCAN.format(
            p0=pack[0].get("page"), p1=pack[-1].get("page")
        ) + "\n\n" + text
        print(f"    包 {i}/{len(packs)} …", flush=True)
        conds = _invoke(prompt)
        for row in _link(conds, pack):
            key = (row.get("page"), (row.get("condition") or "")[:40])
            if key in seen:
                continue
            seen.add(key)
            rows.append(row)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["retrieve", "scan_matchback_hint"], required=True)
    ap.add_argument("--docs", nargs="*", default=DOCS)
    args = ap.parse_args()

    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_dir = ROOT / "eval" / "experiments" / f"raw-pre-company-{args.mode}-{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)

    summary = {"mode": args.mode, "at": stamp, "docs": {}}
    for doc in args.docs:
        print(f"\n=== {doc} / {args.mode} ===", flush=True)
        pdf = str(ROOT / "sample" / f"{doc}.pdf")
        _, index, _ = parse_run(pdf, reuse_index=True)
        t0 = time.time()
        if args.mode == "retrieve":
            rows = run_retrieve(index)
        else:
            rows = run_scan_hint(index)
        rows, bond_drop = _drop_contract_bond_rows(rows)
        if bond_drop:
            print(f"  移出合同保证金 {len(bond_drop)} 条", flush=True)
        elapsed = round(time.time() - t0, 1)
        payload = {"doc": doc, "mode": args.mode, "n": len(rows), "elapsed_s": elapsed, "rows": rows}
        path = out_dir / f"{doc}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        # 人读文本
        lines = [f"# {doc} · {args.mode} · {len(rows)} 条 · {elapsed}s\n"]
        for i, r in enumerate(rows, 1):
            pg = r.get("page")
            num = r.get("number") or ""
            ok = "回链" if r.get("matched") else "未回链"
            lines.append(f"{i}. [p{pg}] [{num}] ({ok}) {r.get('condition')}\n")
        (out_dir / f"{doc}.txt").write_text("".join(lines), encoding="utf-8")
        summary["docs"][doc] = {"n": len(rows), "elapsed_s": elapsed, "path": str(path)}
        print(f"  → {len(rows)} 条  {path}", flush=True)

    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n输出目录: {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
