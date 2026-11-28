"""抽取段：检索 + 每张表一次模型调用 → 报告行 + 条款清单（`Clause`）。

阶段 2 的做法是「搬边界不搬实现」：直接调用 v1 的五个节点函数，检索参数、
提示词、调用次数全都不动，所以输出应当与 v1 等价；只是把产物整理成契约对象，
并把坏行（缺页/缺框/缺原文）单独记账，供比对段与校验段使用。

真正的「抽/比分离」（抽取段不再出 verdict）留到下一轮单独测——那会改变输出，
不能和拆段混在一起。
"""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from tender.contracts import Clause, ContractError, Evidence
from tender.workflow import (
    _emit,
    _merge_dict,
    _merge_section,
    node_biaodan,
    node_hetong,
    node_menkan,
    node_pingfen,
    node_shijian,
    node_zhengming,
)

#: 六个抽取作业：每张表一次模型调用，彼此独立
JOBS = (
    ("门槛与废标", node_menkan),
    ("评分标准", node_pingfen),
    ("证明文件", node_zhengming),
    ("表单", node_biaodan),
    ("关键时间", node_shijian),
    ("中标后合同", node_hetong),
)

TABLES = ("门槛与废标", "应交清单", "关键时间", "评分标准", "中标后合同")
NESTED = {"门槛与废标", "应交清单"}

# 表 → 拼成条款原文的字段
ROW_TEXT_FIELDS = {
    "门槛与废标": ("条件",),
    "证明文件": ("名称",),
    "表单": ("名称", "备注"),
    "关键时间": ("节点", "时间"),
    "评分标准": ("分项", "分值", "标准"),
    "中标后合同": ("项", "内容"),
}

# 叶子表名就是条款类型
KEY_TO_TYPE = {name: name for name in ROW_TEXT_FIELDS}


@dataclass
class ExtractResult:
    rows: dict = field(default_factory=dict)          # 六表行（v1 形状）
    row_of: dict = field(default_factory=dict)        # clause_id → 原始行
    clauses: list = field(default_factory=list)       # list[Clause]
    rejects: list = field(default_factory=list)       # 进不了契约的行 + 原因
    dropped: dict = field(default_factory=dict)
    degraded: dict = field(default_factory=dict)
    missing: list = field(default_factory=list)
    timings: dict = field(default_factory=dict)       # {"extract_s": 秒, "workers": N}


def _text(row: dict, fields: tuple[str, ...]) -> str:
    parts = [str(row.get(f) or "").strip() for f in fields]
    return "；".join(p for p in parts if p)


def _evidence(row: dict) -> tuple[list[Evidence], list[str]]:
    """把一行的 refs 转成 Evidence；没有框/没有原文的记原因。"""
    good, bad = [], []
    for raw in row.get("refs") or []:
        try:
            good.append(Evidence(
                page=raw.get("page") or 0,
                bbox=raw.get("bbox") or [],
                text=(raw.get("text") or "").strip(),
                chapter=raw.get("chapter") or "",
                clause=raw.get("clause") or "",
            ))
        except (ValidationError, ContractError) as e:
            bad.append(str(e).split("\n")[0][:60])
    return good, bad


def _leaf_rows(rows: dict) -> list[tuple[str, list]]:
    """嵌套报告拆成条款用的叶子表。门槛两组合并成一张表。"""
    gate = rows.get("门槛与废标") or {}
    if not isinstance(gate, dict):
        gate = {}
    bundle = rows.get("应交清单") or {}
    if not isinstance(bundle, dict):
        bundle = {}
    return [
        ("门槛与废标", list(gate.get("资格门槛") or []) + list(gate.get("废标检查") or [])),
        ("证明文件", list(bundle.get("证明文件") or [])),
        ("表单", list(bundle.get("表单") or [])),
        ("关键时间", list(rows.get("关键时间") or [])),
        ("评分标准", list(rows.get("评分标准") or [])),
        ("中标后合同", list(rows.get("中标后合同") or [])),
    ]


def _to_clauses(stem: str, rows: dict) -> tuple[list[Clause], dict, list[dict]]:
    clauses, row_of, rejects = [], {}, []
    for table, items in _leaf_rows(rows):
        ctype = KEY_TO_TYPE[table]
        for i, row in enumerate(items or []):
            rid = f"{stem}:{table}:{i:03d}"
            text = _text(row, ROW_TEXT_FIELDS[table])
            if not text:
                rejects.append({"clause_id": rid, "reason": "text_empty"})
                continue
            good, bad = _evidence(row)
            if not good:
                rejects.append({"clause_id": rid, "reason": "no_evidence", "detail": bad[:2], "text": text[:80]})
                continue
            try:
                clause = Clause(id=rid, type=ctype, text=text, evidence=good[0],
                                extra=good[1:], star=bool(row.get("星标")))
            except (ValidationError, ContractError) as e:
                rejects.append({"clause_id": rid, "reason": "clause_invalid", "detail": str(e)[:100]})
                continue
            clauses.append(clause)
            row_of[rid] = row
            if bad:
                rejects.append({"clause_id": rid, "reason": "partial_evidence_dropped", "detail": bad[:2]})
    return clauses, row_of, rejects


def _default_workers() -> int:
    """并发度：默认 6（六张表各一个请求）。设 1 就是串行。"""
    try:
        return max(1, int(os.environ.get("TENDER_MAX_WORKERS", "6")))
    except ValueError:
        return 6


def _run_jobs(state: dict, workers: int) -> list[tuple[str, dict]]:
    """跑六个抽取作业。workers>1 时并发；每个作业带一份 context 副本，
    否则子线程里 `_emit` 读不到进度回调（ContextVar 不跨线程自动继承）。"""
    if workers <= 1:
        return [(name, fn(state)) for name, fn in JOBS]

    out = []
    with ThreadPoolExecutor(max_workers=min(workers, len(JOBS))) as pool:
        futures = [pool.submit(copy_context().run, fn, state) for _, fn in JOBS]
        for (name, _), fut in zip(JOBS, futures):
            out.append((name, fut.result()))
    return out


def run(doc, index, company, workers: int | None = None) -> ExtractResult:
    """跑六个抽取作业（默认并发），返回六表行 + 条款清单。"""
    workers = workers if workers is not None else _default_workers()
    _emit("extract", "running", f"检索并抽取六张表（并发 {workers}）")
    state = {"pdf_path": doc.pdf, "company": company, "index": index}

    t0 = time.time()
    merged: dict = {}
    for _, part in _run_jobs(state, workers):
        for key, value in (part or {}).items():
            if key in ("dropped", "degraded"):
                merged[key] = _merge_dict(merged.get(key) or {}, value)
            elif key in NESTED and isinstance(value, dict):
                merged[key] = _merge_section(merged.get(key) or {}, value)
            else:
                merged[key] = value
    elapsed = round(time.time() - t0, 1)

    rows = {}
    for key in TABLES:
        value = merged.get(key)
        if key in NESTED:
            rows[key] = value or {}
        else:
            rows[key] = value or []
    stem = Path(doc.pdf).stem
    clauses, row_of, rejects = _to_clauses(stem, rows)
    _emit("extract", "done",
          f"六表 {sum(len(items) for _, items in _leaf_rows(rows))} 行，条款 {len(clauses)} 条，{elapsed}s")
    return ExtractResult(
        rows=rows, row_of=row_of, clauses=clauses, rejects=rejects,
        dropped=merged.get("dropped") or {}, degraded=merged.get("degraded") or {},
        missing=merged.get("missing") or [],
        timings={"extract_s": elapsed, "workers": workers},
    )


def dump(ex: ExtractResult, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "extract.clauses.json").write_text(
        json.dumps([c.model_dump() for c in ex.clauses], ensure_ascii=False, indent=2), encoding="utf-8")
    (folder / "extract.rejects.json").write_text(
        json.dumps(ex.rejects, ensure_ascii=False, indent=2), encoding="utf-8")
