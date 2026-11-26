"""
固定四步核对：废标 / 评分 / 材料 / 空位，外加时间和合同。

检索范围写死在节点里，模型不能改去搜哪一章。
"""

import os
import re
import threading
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, TypedDict

import yaml
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from tender.index import TenderIndex
from tender.llm import get_llm
from tender.sections import TYPE_LABEL, required_types_present
from tender.tiers import MUST_FAIL
from tender.tables import (
    CailiaoRow,
    CailiaoTable,
    FeibiaoRow,
    FeibiaoTable,
    HetongTable,
    KongweiTable,
    PingfenTable,
    Ref,
    ShijianTable,
    force_manual_if_no_page,
)


class _CondPack(BaseModel):
    """全扫第一阶段：只抽条件原文（对齐 raw 口径，避免宽 schema 少抽）。"""

    conditions: list[str] = Field(
        default_factory=list,
        description=(
            "会导致投标无效、被否决、资格不合格的条件原文；"
            "或最高限价/投标保证金/有效期等必知情取值结论（逐字摘录）"
        ),
    )


class _VerdictItem(BaseModel):
    i: int = Field(description="条件序号，从 1 起")
    company: str = ""
    verdict: str = Field(default="人工看", description="满足/不满足/无须提供/人工看")


class _VerdictBatch(BaseModel):
    items: list[_VerdictItem] = Field(default_factory=list)


class _MaterialPack(BaseModel):
    """材料全扫第一阶段：只抽证明文件名称，不对照公司。"""

    materials: list[str] = Field(
        default_factory=list,
        description="投标时必须提交的证明文件名称，一条一个名字，照抄原文",
    )

_STAR_RE = re.compile(r"[★▲＊*]")
#: 评标办法正文里的价格分公式：等号 + 乘除号 + 报价/基准价（见 docs/计划/评分规则两种载体.md）
_FORMULA_EQ = re.compile(r"[=＝]")
_FORMULA_OP = re.compile(r"[×＊*／/]")
_FORMULA_WORD = re.compile(r"报价|基准价|价格分|得分")
# 网页核对时由 run_check 设上；命令行不设，_emit 直接返回
_progress_cb: ContextVar = ContextVar("tender_progress", default=None)

# 进程级 LLM 并发闸：表内并发 × 文档级并发会叠乘，超了服务商的并发额度就整份失败。
# deepseek 的额度跟余额挂钩（曾报「concurrency is 5, limit 5」），默认压到 4，可用
# TENDER_LLM_CONCURRENCY 调。
_llm_sem: threading.Semaphore | None = None
_llm_sem_lock = threading.Lock()


def _semaphore() -> threading.Semaphore:
    global _llm_sem
    if _llm_sem is None:
        with _llm_sem_lock:
            if _llm_sem is None:
                try:
                    limit = max(1, int(os.environ.get("TENDER_LLM_CONCURRENCY", "4")))
                except ValueError:
                    limit = 4
                _llm_sem = threading.Semaphore(limit)
    return _llm_sem


def _emit(stage: str, state: str, detail: str = "", **payload) -> None:
    """通知当前阶段。没有回调时不做任何事。"""
    cb = _progress_cb.get()
    if cb is None:
        return
    event = {"stage": stage, "state": state, "detail": detail}
    event.update(payload)
    cb(event)


def _merge_dict(left: dict, right: dict) -> dict:
    """丢弃/降级记录按表名合并，后面的节点不覆盖前面的。"""
    return {**(left or {}), **(right or {})}


class CheckState(TypedDict, total=False):
    pdf_path: str
    company: dict
    index: TenderIndex
    missing: list
    feibiao: list
    pingfen: list
    cailiao: list
    kongwei: list
    shijian: list
    hetong: list
    #: 整行空被丢掉的行：{表名: [{missing, raw}, ...]}
    dropped: Annotated[dict, _merge_dict]
    #: 缺关键字段、降级成人工看的行：{表名: [{missing, raw}, ...]}
    degraded: Annotated[dict, _merge_dict]


def load_company(path) -> dict:
    """读取 company.yaml。"""
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _topk(default: int) -> int:
    """检索条数。段落单位校准出来的默认值是 4–6；换成条款单位后每条更短，
    必须调大才能覆盖同样多的信息，用 `TENDER_TOPK` 覆盖。"""
    try:
        return max(1, int(os.environ.get("TENDER_TOPK") or default))
    except ValueError:
        return default


#: 命中素材的总字数上限。k 调大以后 12 条 × 每条几百字会直接压垮结构化输出
#: （实测 k=12 时模型连续 3 次返回空结果）
HIT_BLOB_MAX_CHARS = 8000


def _hit_blob(hits: list[dict]) -> str:
    """命中拼成提示词。条款模式优先用 `context`（父标题链 + 本条），
    证据仍取 `text`——模型看全链，但 refs 只引命中那一条。

    总长度封顶，超出就丢掉靠后的命中（top-k 已经按相关度排过）。
    """
    parts = []
    used = 0
    for i, h in enumerate(hits, start=1):
        body = h.get("context") or h.get("text") or ""
        # 前附表条目已经是「字段：值」形态，标出来免得模型把它当成待抽的正文条款；
        # 不标的话它会和正文混在一起，抽行时反而更容易漏（温岭 wl-validity 实测）。
        tag = " 【资料表条目·已结构化】" if h.get("kind") == "frontmatter" else ""
        block = (
            f"[{i}] 第{h.get('page')}页 {h.get('section_title')}{tag}\n"
            f"bbox={h.get('bbox')}\n{body}"
        )
        if parts and used + len(block) > HIT_BLOB_MAX_CHARS:
            break
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts) if parts else "（本章无检索结果）"


def _ref_from_hit(h: dict, clause: str = "") -> Ref:
    return Ref(
        page=h.get("page"),
        chapter=h.get("section_title") or "",
        clause=clause,
        text=(h.get("text") or "")[:240],
        bbox=list(h.get("bbox") or []),
    )


def _llm_structured(schema, prompt: str):
    """带限流与重试的结构化调用。"""
    llm = get_llm().with_structured_output(schema, method="function_calling")
    last = None
    for attempt in range(5):
        try:
            with _semaphore():
                result = llm.invoke(prompt)
            if result is None:
                raise ValueError("模型返回空结构化结果")
            return result
        except Exception as exc:  # 网络/限流/结构化输出偶发失败
            last = exc
            if attempt == 4:
                break
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"模型调用连续失败 5 次：{last}")


def _extract(schema, system: str, hits: list[dict], extra: str = "", *, pack_blob: bool = False):
    """用结构化输出从段落抽表。失败重试两次——并发上来以后 429 会变常见。

    `pack_blob=True` 时按全扫包原文送入，不走 `_hit_blob` 的截断。
    """
    body = _pack_blob(hits) if pack_blob else _hit_blob(hits)
    prompt = (
        system
        + "\n\n只使用下面的参考资料。每条 refs 必须能对上资料中的页码。"
        + "资料不够或页码不确定时，结论用「人工看」。不要编造条款。\n\n"
        + extra
        + "\n参考资料：\n"
        + body
    )
    return _llm_structured(schema, prompt)


def _pack_blob(pack: list[dict]) -> str:
    """全扫包正文：与 raw 实验同口径（编号+原文），不用 context、不截断。

    `_hit_blob` 会拼 context/bbox 并按 HIT_BLOB_MAX_CHARS 砍尾——扫包本身已按
    字数切好，再截会系统性漏包尾（限价/保证金/有效期常落在后半段）。
    """
    parts = []
    for c in pack:
        num = c.get("number") or "无编号"
        text = c.get("text") or ""
        page = c.get("page")
        parts.append(f"[p{page}] [{num}] {text}")
    return "\n\n".join(parts)


_PARA_ITEM = re.compile(r"[（(]\s*[1-9]\s*[）)]")
_PARA_SPLIT = re.compile(r"(?=[（(]\s*[1-9]\s*[）)])")
_DIRECTOR_SKIP = ("更换", "临时聘用", "不能胜任", "身兼")


def _split_parallel_gates(conds: list[str]) -> list[str]:
    """（1）（2）（3）（4）… 并列门槛拆成多条。

    北京资格 3.2 把乙级放在（3）、总监任命放在（4）；只拆（1）（2）会丢总监。
    """
    out: list[str] = []
    for c in conds:
        c = (c or "").strip()
        if not c:
            continue
        parts = [p.strip() for p in _PARA_SPLIT.split(c) if p.strip()]
        numbered = [p for p in parts if _PARA_ITEM.match(p)]
        if len(numbered) >= 2:
            # 编号前的标题行（如「3.2 其他特定资格要求：」）丢掉，不单独成门槛
            out.extend(numbered)
            continue
        out.append(c)
    return out


def _director_gate_snippets(text: str) -> list[str]:
    """从条款原文抽出「总监+任命书/注册专业」编号句（非履约换人）。"""
    text = (text or "").strip()
    if "总监理工程师" not in text:
        return []
    if "任命书" not in text and "注册专业" not in text:
        return []
    parts = _split_parallel_gates([text])
    out = []
    for p in parts:
        if "总监理工程师" not in p:
            continue
        if "任命书" not in p and "注册专业" not in p:
            continue
        if any(s in p for s in _DIRECTOR_SKIP):
            continue
        out.append(p)
    return out


def _supplement_qual_director(conds: list[str], pack: list[dict]) -> list[str]:
    """资格包里有总监任命句但模型没抽 → 只补那一编号句，不整段粘贴。"""
    blob = "\n".join(conds)
    if "总监理工程师" in blob and ("任命书" in blob or "注册专业" in blob):
        return conds
    extra = []
    for h in pack:
        for snip in _director_gate_snippets(h.get("text") or ""):
            if snip in conds or snip[:24] in blob:
                continue
            extra.append(snip)
            blob += "\n" + snip
    return conds + extra


def _extract_conditions(system: str, hits: list[dict], extra: str = "") -> list[str]:
    """全扫原料阶段：只抽条件字符串，不要求 refs/verdict（提高覆盖）。"""
    prompt = system + "\n\n" + extra + "\n\n参考资料：\n" + _pack_blob(hits)
    pack = _llm_structured(_CondPack, prompt)
    raw = [c.strip() for c in (pack.conditions or []) if (c or "").strip()]
    raw = _split_parallel_gates(raw)
    return _supplement_qual_director(raw, hits)


def _conditions_to_rows(conds: list[str], pack: list, *, do_match: bool) -> list:
    """条件原文 → FeibiaoRow；需要时 match_back 写 refs。"""
    rows = []
    for c in conds:
        refs = []
        if do_match:
            hit = _match_back(c, pack)
            if hit is not None:
                chunk = _as_hit_chunk(hit)
                label = chunk.get("number") or chunk.get("clause_id") or ""
                refs = [_ref_from_hit(chunk, label)]
        rows.append(FeibiaoRow(
            condition=c, company="", verdict="人工看", refs=refs))
    return rows


def _fill_feibiao_verdicts(rows: list, company: dict) -> None:
    """第二阶段：对照 company 填 company/verdict；不改 condition，不增删行。"""
    if not rows:
        return
    company_yaml = yaml.safe_dump(company or {}, allow_unicode=True)
    batch = 30
    for start in range(0, len(rows), batch):
        chunk = rows[start:start + batch]
        lines = [f"{i}. {r.condition}" for i, r in enumerate(chunk, start=1)]
        prompt = (
            "下面是已抽出的废标/资格条件原文。请对照公司情况，为每条填写 company 与 verdict。\n"
            "verdict 只能是：满足 / 不满足 / 无须提供 / 人工看。\n"
            "只根据**本条**字面要求判定，不要把其它条目的门槛扯进来。\n"
            "对照要点（必须遵守）：\n"
            "- 公司已有「市政公用工程监理乙级」且在有效期内 → 乙级/市政公用资质条判**满足**，"
            "不要因为总监不合格就改判资质不满足\n"
            "- 要求总监注册专业市政公用 + 任命书，而公司 major 不是市政公用或 appointment_letter=false "
            "→ 该总监条判**不满足**\n"
            "- 要求缴纳投标保证金且 company 里 deposit_ready=false → 金额/未缴纳即无效类判**不满足**；"
            "「不收取投标保证金」→ **无须提供**或**满足**\n"
            "- 履约期换人/临时聘用类不是投标资格门槛，可「人工看」\n"
            "不要改写条件，不要新增或删除条目；每条都要回。\n\n"
            f"公司情况：\n{company_yaml}\n\n条件列表：\n" + "\n".join(lines)
        )

        try:
            filled = _llm_structured(_VerdictBatch, prompt)
        except Exception as exc:  # noqa: BLE001
            print(f"  [废标] verdict 回填失败：{exc}", flush=True)
            continue
        by_i = {it.i: it for it in (filled.items or [])}
        for i, r in enumerate(chunk, start=1):
            it = by_i.get(i)
            if it is None:
                continue
            if it.company:
                r.company = it.company
            v = (it.verdict or "").strip()
            if v in ("满足", "不满足", "无须提供", "人工看"):
                r.verdict = v


def _stamp_pages(rows: list) -> None:
    """没页码的行改成人工看。"""
    for row in rows:
        if hasattr(row, "verdict") and row.verdict:
            row.verdict = force_manual_if_no_page(row.refs, row.verdict)


#: 全扫打包的字数上限。按 text 计；过大时 DeepSeek function_calling 易空结果。
FEIBIAO_PACK_CHARS = 7000
#: 相邻包重叠的条款数——防止一条长条款正好落在包边界被切断
FEIBIAO_OVERLAP = 2

#: 废标召回方案（见 docs/计划/实验树.md）。默认 B2（全扫 + 回链 + 提示词）。
_FEIBIAO_MODES = (
    "retrieve",
    "scan",
    "scan_matchback",
    "scan_matchback_hint",
    "hybrid_hint_pack",
)
_WS_FB = re.compile(r"[\s\u3000]+")

#: 检索提示包 query：补回「点名任务」（限价/有效期/保证金/资格），与 A 路径同源并加宽
_FEIBIAO_HINT_QUERY = (
    "否则投标无效 投标无效 无效投标 废标 否决 实质性 拒收 不予受理 资格 "
    "最高限价 预算 超过 报价 投标有效期 投标保证金 不收取 "
    "总监理工程师 资质 乙级 任命书 解密"
)


def feibiao_mode() -> str:
    """当前废标召回叶子。默认 scan_matchback_hint（B2）。"""
    raw = (os.getenv("TENDER_FEIBIAO") or "").strip().lower()
    if raw in _FEIBIAO_MODES:
        return raw
    if os.getenv("TENDER_FEIBIAO_SCAN") == "0":
        return "retrieve"
    return "scan_matchback_hint"


#: 材料召回。默认与废标 B2 同形：全扫 + 回链 + 提示词。不带 hybrid 提示包。
_CAILIAO_MODES = (
    "retrieve",
    "scan",
    "scan_matchback",
    "scan_matchback_hint",
)


def cailiao_mode() -> str:
    """当前材料召回叶子。默认 scan_matchback_hint。"""
    raw = (os.getenv("TENDER_CAILIAO") or "").strip().lower()
    if raw in _CAILIAO_MODES:
        return raw
    if os.getenv("TENDER_CAILIAO_SCAN") == "0":
        return "retrieve"
    return "scan_matchback_hint"


def _pack_for_scan(index, types: list[str], max_chars: int = FEIBIAO_PACK_CHARS,
                   overlap: int = FEIBIAO_OVERLAP) -> list[list[dict]]:
    """把指定章的所有条款 chunk 打包（按页序，不切断条款，相邻包重叠）。

    和 `docs/计划/MapReduce全扫实验.md` 里的 `pack_nodes` 同一套规则，
    区别是这里直接吃索引里的 chunk（已经有 text/page/bbox/context）。
    """
    chunks: list[dict] = []
    for t in types:
        store = index.stores.get(t)
        if store is not None:
            chunks.extend(store.chunks)
    chunks.sort(key=lambda c: (c.get("page") or 0))

    packs, cur, size = [], [], 0
    for c in chunks:
        n = len(c.get("text") or "")
        if cur and size + n > max_chars:
            packs.append(cur)
            cur = cur[-overlap:] if overlap else []
            size = sum(len(x.get("text") or "") for x in cur)
        cur.append(c)
        size += n
    if cur:
        packs.append(cur)
    return packs


def _norm_feibiao(s: str) -> str:
    return _WS_FB.sub("", s or "")


def _match_back(cond: str, pack: list):
    """条件原文 → 包内条款（前缀互含 40 字）。

    返回 pack 里的原元素（chunk dict 或 ClauseNode），找不到返回 None。
    """
    a = _norm_feibiao(cond)
    if len(a) < 6:
        return None
    for item in pack:
        text = item.get("text") if isinstance(item, dict) else getattr(item, "text", "")
        b = _norm_feibiao(text or "")
        if len(b) < 6:
            continue
        k = min(len(a), len(b), 40)
        if a[:k] in b or b[:k] in a:
            return item
    return None


def _as_hit_chunk(item) -> dict:
    """match_back 命中 → `_ref_from_hit` 可用的 chunk dict。"""
    if isinstance(item, dict):
        return item
    return {
        "text": getattr(item, "text", "") or "",
        "page": getattr(item, "page_start", None) or getattr(item, "page", None),
        "section_title": "",
        "bbox": list(getattr(item, "bbox", None) or []),
        "clause_id": getattr(item, "id", "") or "",
        "number": getattr(item, "number", "") or "",
        "context": "",
        "kind": "clause",
    }


def _relink_feibiao_rows(rows: list, pack: list) -> None:
    """用 condition 回链条款；命中则用代码写的 refs 覆盖模型页码。

    匹配失败时**保留**模型 refs（全扫偶发改写导致对不上原文）——
    旧逻辑清空 refs 只会制造无页「人工看」，对门禁/定位没有好处。
    """
    for r in rows:
        hit = _match_back(getattr(r, "condition", "") or "", pack)
        if hit is None:
            continue
        chunk = _as_hit_chunk(hit)
        label = chunk.get("number") or chunk.get("clause_id") or ""
        r.refs = [_ref_from_hit(chunk, label)]


def _dedup_feibiao(rows: list) -> list:
    """跨包去重：同一条款被两个包抽到，合并 refs。

    key = (page, clause, condition前缀)——同一 3.2 里（3）乙级与（4）总监
    会回链到同一编号，不能只按 (page, clause) 合并，否则门槛被吃掉。
    """
    seen: dict[tuple, object] = {}
    out = []
    for r in rows:
        ref = (r.refs or [None])[0]
        page = getattr(ref, "page", None) if ref is not None else None
        clause = (getattr(ref, "clause", "") or "") if ref is not None else ""
        cond_key = _norm_feibiao(r.condition or "")[:32]
        if page is not None or clause:
            key = (page, clause, cond_key)
        else:
            key = ("txt", cond_key)
        if key in seen:
            kept = seen[key]
            have = {(getattr(x, "page", None), getattr(x, "text", "")[:20]) for x in kept.refs}
            for x in r.refs:
                if (getattr(x, "page", None), getattr(x, "text", "")[:20]) not in have:
                    kept.refs.append(x)
            continue
        seen[key] = r
        out.append(r)
    return out


#: 行级校验用的后果词。比 `MUST_FAIL` 多几个泛词——模型抽出的条件句常有「否则/未按/不予」。
_FEIBIAO_CONSEQ = tuple(MUST_FAIL) + ("否则", "未按", "不得", "不予", "无效")

#: 合同侧保证金——默认不进废标表（与 verify `table_exclusive` 同口径）
_CONTRACT_BONDS = ("履约保证金", "质量保证金", "质保金", "农民工工资保证金")
_CONTRACT_BOND_INVALID = ("投标无效", "废标", "不提交", "未提交", "拒不提交", "拒绝提交")


def _feibiao_row_blob(row) -> str:
    """后果词检查用全文：condition + note + 各 refs 原文（回链后后果常在 refs）。"""
    parts = [getattr(row, "condition", "") or "", getattr(row, "note", "") or ""]
    for ref in getattr(row, "refs", None) or []:
        parts.append(getattr(ref, "text", "") or "")
    return " ".join(parts)


def _row_text_for_bond_filter(row) -> tuple[str, str]:
    """统一取 (全文, verdict)，兼容 FeibiaoRow 与 raw dict。"""
    if isinstance(row, dict):
        parts = [str(row.get(k) or "") for k in ("condition", "note", "company", "ref_text")]
        for ref in row.get("refs") or []:
            if isinstance(ref, dict):
                parts.append(str(ref.get("text") or ""))
        return "；".join(parts), str(row.get("verdict") or "")
    return _feibiao_row_blob(row), str(getattr(row, "verdict", "") or "")


def _is_contract_bond_row(row) -> bool:
    """履约/质量等合同保证金行 → True（应从废标表移出）。

    含「投标保证金」的行保留（区分两笔钱）。原文写明不交即废标/已判不满足则保留。
    """
    text, verdict = _row_text_for_bond_filter(row)
    if "投标保证金" in text:
        return False
    if not any(k in text for k in _CONTRACT_BONDS):
        return False
    if any(w in text for w in _CONTRACT_BOND_INVALID) or verdict == "不满足":
        return False
    return True


def _drop_contract_bond_rows(rows: list) -> tuple[list, list]:
    """废标原料去噪：合同类保证金移出，记入第二返回值。"""
    keep, dropped = [], []
    for r in rows:
        (dropped if _is_contract_bond_row(r) else keep).append(r)
    return keep, dropped


def _split_by_consequence(rows: list) -> tuple[list, list]:
    """按「有没有后果」把行分两组：有后果词的 / 待标记的。

    只标记不删。全扫后 condition 常是资格半句、后果在 refs 原文里——
    必须看 blob，不能只看 condition（否则大量误标「无后果词」）。
    ★ 行豁免：正则补行文案本身不含后果词。
    """
    keep, drop = [], []
    for r in rows:
        blob = _feibiao_row_blob(r)
        if getattr(r, "star", False) or any(k in blob for k in _FEIBIAO_CONSEQ):
            keep.append(r)
        else:
            drop.append(r)
    return keep, drop


def _feibiao_scan_extra(*, hint: bool = False) -> str:
    """全扫第一阶段提示词：只抽条件，不带 company（避免「对照公司」压覆盖）。"""
    extra = (
        "只抽条件原文，不要写公司对照、不要给 verdict、不要编页码。\n"
        "判断标准：**这一条如果不满足，投标人会不会被废标、否决、或资格不合格？"
        "或原文已经给出「不收取 / 最高限价」等必须知情的取值结论。**"
        "\n- 操作说明、纯定义、纯履约期约束（监理不得身兼两职）→ **不要抽**"
        "\n- **履约保证金 / 质量保证金 / 质保金**是合同约束 → **不要抽**"
        "（即便「不收取」也不要抽）"
        "\n- **一条一个门槛**：资质、人员任命、保证金、限价、有效期等不要合成一条。"
        "原文用（1）（2）或分号并列时，**拆成多条，每一半都要留**，禁止只输出（1）丢掉（2）"
        "（例：乙级资质一条 + 总监理工程师/任命书/注册专业一条；两门都要）"
        "\n- **资格审查里的总监门槛**（任命书、注册专业市政公用）必须抽；"
        "合同/履约章里「更换总监」「不得临时聘用」是履约约束，不要当成资格门槛来凑"
        "\n- 下列原文出现则**必须抽**："
        "\n  · 资格/资质/人员任命/信用/联合体等门槛"
        "\n  · 最高限价 / 预算 / 超过即无效"
        "\n  · 投标有效期（天数或不足即无效）"
        "\n  · 投标保证金（含「不收取」；勿与履约保证金混淆）"
        "\n  · 解密时限、评标基准价相关否决"
        "\n- 逐字摘录，不要改写；同一门槛只输出一次；没有则空数组"
    )
    if hint:
        extra += (
            "\n\n再次确认本段是否遗漏：最高限价、预算、投标有效期、投标保证金（含不收取）、"
            "解密时限、乙级资质、总监理工程师任命（与资质分两条且都要有）、评标基准价否决。"
            "\n不要把履约保证金抽进来；不要用履约换人句代替资格总监条。"
        )
    return extra


def _feibiao_extra(company: dict, *, hint: bool = False) -> str:
    """兼容旧调用：检索宽表仍可用；全扫已改走 `_feibiao_scan_extra`。"""
    extra = "公司情况：\n" + yaml.safe_dump(company, allow_unicode=True)
    extra += "\n抽出会导致投标无效或资格不合格的条件，对照公司情况给结论。"
    extra += _feibiao_scan_extra(hint=hint)
    return extra


def _feibiao_retrieve_extra(company: dict) -> str:
    """检索模式短提示——不要加「抽 0 条也对」（实测会少抽）。"""
    extra = "公司情况：\n" + yaml.safe_dump(company, allow_unicode=True)
    extra += "\n抽出会导致投标无效或资格不合格的条件，对照公司情况给结论。"
    extra += "带 ★ 或 ▲ 的条款 star=true，放在列表前面。"
    return extra


def _feibiao_hint_pack_extra(company: dict) -> str:
    """B3 提示包专用：点名限价/有效期/保证金/资格，允许取值结论。"""
    extra = _feibiao_retrieve_extra(company)
    extra += (
        "\n本包是检索点名的高相关条款，请优先抽出："
        "\n- 最高限价/预算及超限无效"
        "\n- 投标有效期不足即无效"
        "\n- 投标保证金（含「本项目不收取」——须抽成结论行）"
        "\n- 资质/总监理工程师/任命书等资格门槛（对照公司给 verdict）"
        "\n- 解密时限相关否决"
        "\ncondition 照抄原文；不要编页码。"
    )
    return extra


def _extract_hint_pack(index, types: list[str], *, do_match: bool = True
                       ) -> tuple[list, list[dict], list]:
    """检索提示包：条件优先抽取，专补取值/资格漏抽。"""
    hits = index.search(_FEIBIAO_HINT_QUERY, types, k=_topk(8))
    if not hits:
        return [], [], []
    conds = _extract_conditions(
        "你在抽取废标/资格/限价/保证金/有效期相关条件（检索点名包）。",
        hits,
        _feibiao_scan_extra(hint=True),
    )
    rows = _conditions_to_rows(conds, hits, do_match=do_match)
    return rows, hits, []


def node_feibiao(state: CheckState) -> dict:
    """废标：默认 B2=全扫+回链+提示词；B3=再加检索提示包；可回退 retrieve（A）。

    全扫路径：先抽条件（对齐 raw）→ 回链/去噪 → 再对照 company 填 verdict。
    方案树见 `docs/计划/实验树.md`。格式章刻意不扫（履约保证金模板会串表）。
    """
    mode = feibiao_mode()
    do_scan = mode != "retrieve"
    do_match = mode in ("scan_matchback", "scan_matchback_hint", "hybrid_hint_pack")
    do_hint = mode in ("scan_matchback_hint", "hybrid_hint_pack")
    do_hint_pack = mode == "hybrid_hint_pack"

    print(f"  [废标] 模式 {mode}"
          f"（{'全扫' if do_scan else '检索'}"
          f"{'+回链' if do_match else ''}"
          f"{'+提示' if do_hint else ''}"
          f"{'+提示包' if do_hint_pack else ''}）", flush=True)
    _emit("feibiao", "running", f"废标召回 {mode}")

    types = ["invite", "notice", "qualify", "score", "demand"]
    miss = [TYPE_LABEL[t] for t in required_types_present(state["index"].sections, types)]

    if do_scan:
        packs = _pack_for_scan(state["index"], types)
        all_rows = []
        all_chunks: list[dict] = []
        pack_dropped: list = []
        for pi, pack in enumerate(packs, 1):
            head = (f"你在抽取废标/资格条件。这是全文第 {pi}/{len(packs)} 段"
                    f"（第 {pack[0].get('page')}–{pack[-1].get('page')} 页）。")
            conds = _extract_conditions(head, pack, _feibiao_scan_extra(hint=do_hint))
            rows_part = _conditions_to_rows(conds, pack, do_match=do_match)
            all_rows.extend(rows_part)
            all_chunks.extend(pack)
            _emit("feibiao", "running",
                  f"全扫 {pi}/{len(packs)} 段：累计 {len(all_rows)} 条")

        if do_hint_pack:
            hint_rows, hint_hits, hint_dropped = _extract_hint_pack(
                state["index"], types, do_match=do_match)
            all_rows.extend(hint_rows)
            all_chunks.extend(hint_hits)
            pack_dropped.extend(hint_dropped)
            packs = list(packs) + ([hint_hits] if hint_hits else [])
            print(f"  [废标] 提示包 +{len(hint_rows)} 条（hits {len(hint_hits)}）", flush=True)
            _emit("feibiao", "running", f"提示包补 {len(hint_rows)} 条")

        before = len(all_rows)
        all_rows = _dedup_feibiao(all_rows)
        after_dedup = len(all_rows)
        all_rows, no_conseq = _split_by_consequence(all_rows)
        for _r in no_conseq:
            tag = "无后果词·待确认"
            if tag not in (_r.note or ""):
                _r.note = f"{(_r.note or '').strip()} [{tag}]".strip()
        all_rows = all_rows + no_conseq
        # 抽取层去噪：履约/质量保证金不进废标（校验段仍会再扫一遍）
        all_rows, bond_drop = _drop_contract_bond_rows(all_rows)
        for r in bond_drop:
            pack_dropped.append({
                "missing": [],
                "raw": r.model_dump() if hasattr(r, "model_dump") else r,
                "reason": "table_exclusive",
            })
        if bond_drop:
            print(f"  [废标] 移出合同保证金 {len(bond_drop)} 条", flush=True)
        # 第二阶段：对照公司填 verdict（不影响条件覆盖）
        _emit("feibiao", "running", f"对照公司回填 {len(all_rows)} 条")
        _fill_feibiao_verdicts(all_rows, state.get("company") or {})
    else:
        hits = state["index"].search(_FEIBIAO_HINT_QUERY, types, k=_topk(8))
        table_r = _extract(FeibiaoTable, "你在抽取废标/资格条件。", hits,
                           _feibiao_retrieve_extra(state["company"]))
        all_rows = list(table_r.rows)
        all_chunks = list(hits)
        pack_dropped = list(table_r.dropped_rows)
        packs = [hits]
        all_rows, bond_drop = _drop_contract_bond_rows(all_rows)
        for r in bond_drop:
            pack_dropped.append({
                "missing": [],
                "raw": r.model_dump() if hasattr(r, "model_dump") else r,
                "reason": "table_exclusive",
            })
        before = after_dedup = len(all_rows)
        no_conseq = []

    table = FeibiaoTable(rows=all_rows)
    from tender.tiers import fill as fill_tiers, stamp_feibiao_roles
    fill_tiers(table.rows)
    stamp_feibiao_roles(table.rows)
    # #region agent log
    try:
        import json as _json
        import time as _time
        from tender.tiers import QUALIFY as _QUAL
        _tagged = []
        for _r in table.rows:
            if "无后果词" not in (_r.note or ""):
                continue
            _blob = (_r.condition or "") + " " + " ".join(
                getattr(_x, "text", "") or "" for _x in (_r.refs or []))
            _tagged.append({
                "cond": (_r.condition or "")[:48],
                "kind": _r.kind,
                "tier": _r.tier,
                "qualify": [w for w in _QUAL if w in _blob],
            })
        with open("/Users/ning/Desktop/tender-lint/.cursor/debug-e98fce.log", "a", encoding="utf-8") as _f:
            _f.write(_json.dumps({
                "sessionId": "e98fce",
                "hypothesisId": "A-B",
                "location": "workflow.py:node_feibiao",
                "message": "无后果词行仍在废标表，并已按 kind 分组",
                "data": {
                    "tagged": len(_tagged),
                    "table_rows": len(table.rows),
                    "marked_then_kept": len(no_conseq),
                    "kinds": {
                        "资格门槛": sum(1 for x in _tagged if x["kind"] == "资格门槛"),
                        "无效情形": sum(1 for x in _tagged if x["kind"] == "无效情形"),
                    },
                    "samples": _tagged[:12],
                },
                "timestamp": int(_time.time() * 1000),
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass
    # #endregion
    already_star = {ref.page for row in table.rows if row.star for ref in row.refs}
    for h in all_chunks:
        if _STAR_RE.search(h.get("text") or "") and h.get("page") not in already_star:
            table.rows.insert(0, FeibiaoRow(
                condition="带 ★ 的实质性条款（正则命中，待确认是否不满足即无效）",
                company="需逐条人工看",
                verdict="人工看",
                star=True,
                refs=[_ref_from_hit(h, "★")],
            ))
            break
    table.rows.sort(key=lambda r: (not r.star, r.verdict != "不满足"))
    _stamp_pages(table.rows)
    rows = [r.model_dump() for r in table.rows]
    print(f"  [废标] {mode} {len(packs)} 包 → 原始 {before} 条"
          f" → 去重 {after_dedup} 条（合并 {before - after_dedup}）"
          f" → 落表 {len(rows)} 条（标无后果词 {len(no_conseq)}）", flush=True)
    _emit("feibiao", "done",
          f"{len(rows)} 条（{mode} {len(packs)} 包，标无后果词 {len(no_conseq)}）",
          rows=rows, missing=miss)
    return {
        "feibiao": rows,
        "missing": miss,
        "dropped": {"feibiao": pack_dropped},
        "degraded": {"feibiao": table.degraded_rows},
    }


def _looks_score_formula(text: str) -> bool:
    """评标办法里的价格分公式：等号、乘除、报价/基准价同时出现。"""
    if not text:
        return False
    if not _FORMULA_EQ.search(text) or not _FORMULA_OP.search(text):
        return False
    return bool(_FORMULA_WORD.search(text))


def _formula_hits(index: TenderIndex, types: list[str]) -> list[dict]:
    """score 章内硬扫公式，不靠 BM25 词频。短算式（温岭 p18）否则排不进 top-k。"""
    hits = []
    seen = set()
    for typ in types:
        store = index.stores.get(typ)
        if store is None:
            continue
        for chunk in store.chunks or []:
            # 2026-11-23：chunk 不再带 blocks，直接在整段文本上正则找公式。
            # 公式段通常很短，整段匹配不影响命中；`_looks_score_formula` 本身就是正则。
            _txt = chunk.get("text") or ""
            needle = _txt if _looks_score_formula(_txt) else ""
            if not needle:
                continue
            key = (chunk.get("page"), needle[:40])
            if key in seen:
                continue
            seen.add(key)
            hits.append(store._hit(needle, chunk))
    hits.sort(key=lambda h: h.get("page") or 0)
    return hits


def _new_pingfen_rows(existing, incoming) -> list:
    """表里已有的评分项，正文不再重复进表。"""
    seen = {r.item[:12] for r in existing if getattr(r, "item", "")}
    extra = []
    for r in incoming:
        if not r.item:
            continue
        if r.item[:12] in seen:
            continue
        if any(r.item[:12] in s[:12] or s[:12] in r.item[:12] for s in seen):
            continue
        extra.append(r)
        seen.add(r.item[:12])
    return extra


def node_pingfen(state: CheckState) -> dict:
    """评分：表抽行；没表时打包评标章。表外公式只靠符号扫描。"""
    print("  [评分] 抽取评分项，并调用模型", flush=True)
    _emit("pingfen", "running", "抽取评分项")
    types = ["score"]
    if required_types_present(state["index"].sections, types):
        print("  [评分] 未切到评标章", flush=True)
        rows = [{
            "item": "人工看：未切到评标章",
            "score": "",
            "standard": "",
            "company": "",
            "estimate": "",
            "refs": [],
        }]
        _emit("pingfen", "done", "未切到评标章", rows=rows)
        return {"pingfen": rows}
    extra = "公司情况：\n" + yaml.safe_dump(state["company"], allow_unicode=True)
    extra += "\n抽出评分项、分值、标准；能对照公司材料的写上预估，主观分写「主观分，不预估」。"
    # 评分表普遍是两级的：「标准分」下面分「分项 / 合计」。不分清就会把
    # 「合计 10 分」当成单项分值——三条各 10 分，加起来 30 分。
    extra += ("\n表可能有两级表头（例如「标准分」下面分「分项」和「合计」）。"
              "「分项」是这一项的分值，「合计」是本类几项之和——score 填分项，不要填合计。")

    tables = [t for t in (getattr(state["index"], "tables", None) or [])
              if t.kind == "pingfen" and t.rows]
    rows, dropped, degraded = [], [], []

    if tables:
        _emit("pingfen", "running", f"按表抽取（{len(tables)} 张）")
        for t in tables:
            # 整表 HTML 进 prompt：合并关系（rowspan/colspan）和两级表头都在里面，
            # 比切成若干条款段落再让模型自己拼回去靠谱。
            hit = {
                "text": f"【{t.id} 第{t.pages}页】\n{t.to_html()}",
                "page": t.pages[0] if t.pages else 0,
                "bbox": t.bbox,
            }
            part = _extract(PingfenTable, f"你在抽取评分项。这是评分表 {t.id}，整张表给你。",
                            [hit], extra)
            rows += part.rows
            dropped += part.dropped_rows
            degraded += part.degraded_rows
            print(f"  [评分] {t.id} → {len(part.rows)} 条", flush=True)
    else:
        # 没认出评分表：评标章按包送入，不走检索。符合性审查归废标，不要抽进来。
        packs = _pack_for_scan(state["index"], types)
        _emit("pingfen", "running", f"评标章打包（{len(packs)} 段）")
        for pi, pack in enumerate(packs, 1):
            head = (
                f"你在抽取评分项。这是评标办法第 {pi}/{len(packs)} 段"
                f"（第 {pack[0].get('page')}–{pack[-1].get('page')} 页）。"
                "不要抽符合性审查，不要抽投标无效。"
            )
            part = _extract(PingfenTable, head, pack, extra, pack_blob=True)
            fresh = _new_pingfen_rows(rows, part.rows)
            rows += fresh
            dropped += part.dropped_rows
            degraded += part.degraded_rows
            print(f"  [评分] 评标章 {pi}/{len(packs)} → {len(fresh)} 条", flush=True)

    # 表外公式：评标章内按符号扫全，不再检索。
    text_hits = _formula_hits(state["index"], types)
    extra_rows = []
    if text_hits:
        part = _extract(PingfenTable, "你在抽取写在表外的评分规则（如价格分计算公式）。",
                        text_hits, extra)
        extra_rows = _new_pingfen_rows(rows, part.rows)
        rows += extra_rows
        dropped += part.dropped_rows
        degraded += part.degraded_rows
    print(f"  [评分] 表外补充 {len(extra_rows)} 条", flush=True)

    # 客观/主观：主观分不预估（评委会裁量，模型给不出可信估值）
    from tender.tiers import fill_pingfen
    fill_pingfen(rows)
    payload = [r.model_dump() for r in rows]
    subj = sum(1 for r in payload if r.get("nature") == "主观")
    print(f"  [评分] {len(payload)} 条（主观 {subj} 条不预估）", flush=True)
    _emit("pingfen", "done", f"{len(payload)} 条", rows=payload)
    return {
        "pingfen": payload,
        "dropped": {"pingfen": dropped},
        "degraded": {"pingfen": degraded},
    }


def _cailiao_scan_extra(*, hint: bool = False) -> str:
    """材料全扫第一阶段：只抽证明文件名，不带 company。"""
    extra = (
        "只抽投标时必须提交的证明文件名称，一条一个名字。\n"
        "不要写公司对照、不要给 verdict、不要编页码，不要写表内空格、单价、数量。\n"
        "要抽：执照、资质证书、身份证明、授权委托书、社保证明、业绩证明、声明函、承诺函、"
        "人员证书、信用承诺，以及投标保证金（含「不收取」）。\n"
        "不要抽：\n"
        "- 履约保证金、质量保证金、质保金、农民工工资保证金（中标后合同，不是投标证明）\n"
        "- 支付、验收、违约、更换人员、工期、服务期\n"
        "- 空白表和函的名字（开标一览表、投标函、偏离表、质疑函、投诉书）。这些归表单\n"
        "- 「如营业执照、事业单位法人证书、执业许可证、自然人身份证等」这种举例，"
        "企业投标只留营业执照，不要把事业单位证书、执业许可证、自然人身份证拆成必交材料\n"
        "要单独抽的附带证明：表注写「须随表提交」的证书复印件、社保证明、业绩合同或验收证明。"
        "抽证明本身，不抽那张表的名字。\n"
        "名称照抄原文里的文件名，不要改写成句子。没有则空数组。"
    )
    if hint:
        extra += (
            "\n\n再次确认本段是否遗漏：营业执照、资质证书、法定代表人身份证明、"
            "授权委托书、社会保险、人员证书复印件、业绩合同或验收证明、声明函、承诺函、"
            "投标保证金（含不收取）。"
            "\n企业主体只留营业执照。不要把履约保证金、质量保证金、开标一览表、投标函，"
            "以及举例里的事业单位证书、执业许可证、自然人身份证抽进来。"
        )
    return extra


def _extract_material_names(system: str, hits: list[dict], extra: str = "") -> list[str]:
    """全扫原料：只收证明文件名称。"""
    prompt = system + "\n\n" + extra + "\n\n参考资料：\n" + _pack_blob(hits)
    pack = _llm_structured(_MaterialPack, prompt)
    out: list[str] = []
    seen: set[str] = set()
    for name in pack.materials or []:
        name = (name or "").strip()
        key = _norm_feibiao(name)
        if len(key) < 2 or key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


def _name_keys(name: str) -> list[str]:
    """整名优先；括号前的文件名作第二键（模型常把「不收取」写进名字）。"""
    keys = []
    for raw in (name, re.split(r"[（(]", name or "", maxsplit=1)[0]):
        key = _norm_feibiao(raw)
        if len(key) >= 2 and key not in keys:
            keys.append(key)
    return keys


def _match_material(name: str, pack: list):
    """材料名常常短于 6 字，按整名包含匹配，取最短条款。"""
    keys = _name_keys(name)
    if not keys:
        return None
    best = None
    best_len = None
    best_rank = None
    for item in pack:
        text = item.get("text") if isinstance(item, dict) else getattr(item, "text", "")
        b = _norm_feibiao(text or "")
        if not b:
            continue
        rank = next((i for i, key in enumerate(keys) if key in b), None)
        if rank is None:
            continue
        blen = len(b)
        if best is None or rank < best_rank or (rank == best_rank and blen < best_len):
            best = item
            best_len = blen
            best_rank = rank
    return best


def _supplement_attached_proofs(names: list[str], pack: list[dict]) -> list[str]:
    """格式章表注里的证书、社保，模型常当成空白表丢掉，这里按原文补名称。"""
    blob = "\n".join(names)
    text = "\n".join((h.get("text") or "") for h in pack)
    extra = []
    if "证书复印件" not in blob and "须随表提交" in text and "证书复印件" in text:
        extra.append("证书复印件")
    if "社会保险" not in blob and "社会保险" in text and "证明材料" in text:
        extra.append("社会保险的证明材料")
    return names + extra


def _materials_to_rows(names: list[str], pack: list, *, do_match: bool) -> list:
    """名称 → CailiaoRow；需要时按名称回链 refs。"""
    rows = []
    for name in names:
        refs = []
        if do_match:
            hit = _match_material(name, pack)
            if hit is not None:
                chunk = _as_hit_chunk(hit)
                label = chunk.get("number") or chunk.get("clause_id") or ""
                refs = [_ref_from_hit(chunk, label)]
        rows.append(CailiaoRow(material=name, company="", verdict="人工看", refs=refs))
    return rows


def _dedup_cailiao(rows: list) -> list:
    """跨包去重：同名合并 refs；只多了括号说明的并进短名。"""
    seen: dict[str, CailiaoRow] = {}
    out = []
    for r in rows:
        key = _norm_feibiao(r.material or "")
        if not key:
            continue
        if key in seen:
            _merge_cailiao_refs(seen[key], r)
            continue
        seen[key] = r
        out.append(r)
    out.sort(key=lambda r: len(_norm_feibiao(r.material or "")))
    kept: list[CailiaoRow] = []
    for r in out:
        key = _norm_feibiao(r.material or "")
        host = next((
            k for k in kept
            if _paren_extension(_norm_feibiao(k.material or ""), key)
        ), None)
        if host is not None:
            _merge_cailiao_refs(host, r)
            continue
        kept.append(r)
    return kept


def _paren_extension(short: str, long: str) -> bool:
    """长名只是短名加了括号说明，例如「投标保证金（本项目不收取）」。"""
    if not short or not long.startswith(short) or len(long) == len(short):
        return False
    return long[len(short):].startswith(("（", "("))


def _merge_cailiao_refs(kept, extra) -> None:
    have = {(getattr(x, "page", None), (getattr(x, "text", "") or "")[:20]) for x in kept.refs}
    for x in extra.refs:
        mark = (getattr(x, "page", None), (getattr(x, "text", "") or "")[:20])
        if mark not in have:
            kept.refs.append(x)
            have.add(mark)


def _cailiao_bond_text(row) -> str:
    parts = [getattr(row, "material", "") or "", getattr(row, "note", "") or ""]
    for ref in getattr(row, "refs", None) or []:
        parts.append(getattr(ref, "text", "") or "")
    return " ".join(parts)


def _drop_cailiao_contract_rows(rows: list) -> tuple[list, list]:
    """履约/质量等合同保证金不进证明文件。含「投标保证金」的行留下。"""
    keep, dropped = [], []
    for r in rows:
        text = _cailiao_bond_text(r)
        if "投标保证金" in text:
            keep.append(r)
            continue
        if any(k in text for k in _CONTRACT_BONDS):
            dropped.append(r)
            continue
        keep.append(r)
    return keep, dropped


def _fill_cailiao_verdicts(rows: list, company: dict) -> None:
    """第二阶段：对照 company 填结论。不改材料名，不增删行。"""
    if not rows:
        return
    company_yaml = yaml.safe_dump(company or {}, allow_unicode=True)
    batch = 30
    for start in range(0, len(rows), batch):
        chunk = rows[start:start + batch]
        lines = []
        for i, r in enumerate(chunk, start=1):
            snip = ""
            if r.refs:
                snip = (r.refs[0].text or "").replace("\n", " ")[:80]
            line = f"{i}. {r.material}"
            if snip:
                line += f"（原文：{snip}）"
            lines.append(line)
        prompt = (
            "下面是已抽出的投标证明文件名称。请对照公司情况，为每条填写 company 与 verdict。\n"
            "verdict 只能是：满足 / 不满足 / 无须提供 / 人工看。\n"
            "只根据本条名称判定，不要把其它材料的缺口扯进来。\n"
            "对照要点：\n"
            "- 公司 qualifications、staff、director、performance 里能对上这项证明 → 满足\n"
            "- 公司明确没有，或对应字段为 false → 不满足\n"
            "- 仅联合体才要提交，而 joint_venture 不是 true → 无须提供\n"
            "- 投标保证金写明不收取 → 无须提供\n"
            "- 代理机构或采购人代查、信用网站查询 → 无须提供\n"
            "- 对不上公司字段 → 人工看\n"
            "不要改写材料名称，不要新增或删除条目；每条都要回。\n\n"
            f"公司情况：\n{company_yaml}\n\n材料列表：\n" + "\n".join(lines)
        )
        try:
            filled = _llm_structured(_VerdictBatch, prompt)
        except Exception as exc:  # noqa: BLE001
            print(f"  [材料] verdict 回填失败：{exc}", flush=True)
            continue
        by_i = {it.i: it for it in (filled.items or [])}
        for i, r in enumerate(chunk, start=1):
            it = by_i.get(i)
            if it is None:
                continue
            if it.company:
                r.company = it.company
            v = (it.verdict or "").strip()
            if v in ("满足", "不满足", "无须提供", "人工看"):
                r.verdict = v
    _stamp_uncharged_bid_bond(rows)


def _stamp_uncharged_bid_bond(rows: list) -> None:
    """原文写明不收取投标保证金时，不因 deposit_ready=false 判成要交。"""
    for r in rows:
        if "投标保证金" not in (getattr(r, "material", "") or ""):
            continue
        if any(w in _cailiao_bond_text(r) for w in ("不收取", "无需缴纳", "无须缴纳", "免交")):
            r.verdict = "无须提供"


def node_cailiao(state: CheckState) -> dict:
    """材料：默认全扫+回链+提示词；TENDER_CAILIAO=retrieve 走原来的检索。

    章范围不变：须知、资格、格式。全扫先抽名称，再对照公司。
    表单名仍由 node_kongwei 抽，这里不要开标一览表、投标函。
    """
    mode = cailiao_mode()
    do_scan = mode != "retrieve"
    do_match = mode in ("scan_matchback", "scan_matchback_hint")
    do_hint = mode == "scan_matchback_hint"
    types = ["notice", "qualify", "format"]

    if not do_scan:
        print("  [材料] 检索须知、资格、格式，并调用模型", flush=True)
        _emit("cailiao", "running", "检索须知、资格、格式")
        hits = state["index"].search(
            "应提供 证明 证书 营业执照 保证金 授权委托 声明函", types, k=_topk(8))
        extra = "公司情况：\n" + yaml.safe_dump(state["company"], allow_unicode=True)
        extra += "\n列出必须提交的证明材料，对照公司有没有。代理机构代查的标「无须提供」。"
        table = _extract(CailiaoTable, "你在抽取投标须提交的材料。", hits, extra)
        _stamp_pages(table.rows)
        from tender.tiers import stamp_roles as _stamp_roles
        _stamp_roles(table.rows, "格式")
        rows = [r.model_dump() for r in table.rows]
        print(f"  [材料] {len(rows)} 条", flush=True)
        _emit("cailiao", "done", f"{len(rows)} 条", rows=rows)
        return {
            "cailiao": rows,
            "dropped": {"cailiao": table.dropped_rows},
            "degraded": {"cailiao": table.degraded_rows},
        }

    print(f"  [材料] 模式 {mode}"
          f"（全扫{'+回链' if do_match else ''}{'+提示' if do_hint else ''}）", flush=True)
    _emit("cailiao", "running", f"材料召回 {mode}")
    packs = _pack_for_scan(state["index"], types)
    all_rows: list = []
    for pi, pack in enumerate(packs, 1):
        if not pack:
            continue
        head = (f"你在抽取投标须提交的证明文件。这是全文第 {pi}/{len(packs)} 段"
                f"（第 {pack[0].get('page')}–{pack[-1].get('page')} 页）。")
        names = _extract_material_names(head, pack, _cailiao_scan_extra(hint=do_hint))
        names = _supplement_attached_proofs(names, pack)
        all_rows.extend(_materials_to_rows(names, pack, do_match=do_match))
        _emit("cailiao", "running", f"全扫 {pi}/{len(packs)} 段：累计 {len(all_rows)} 条")

    before = len(all_rows)
    all_rows = _dedup_cailiao(all_rows)
    after_dedup = len(all_rows)
    all_rows, bond_drop = _drop_cailiao_contract_rows(all_rows)
    dropped = [{
        "missing": [],
        "raw": r.model_dump(),
        "reason": "table_exclusive",
    } for r in bond_drop]
    if bond_drop:
        print(f"  [材料] 移出合同保证金 {len(bond_drop)} 条", flush=True)
    if do_match:
        missed = [r for r in all_rows if not r.refs]
        all_rows = [r for r in all_rows if r.refs]
        for r in missed:
            dropped.append({
                "missing": ["refs"],
                "raw": r.model_dump(),
                "reason": "no_ref",
            })
        if missed:
            print(f"  [材料] 回链失败丢掉 {len(missed)} 条", flush=True)
    _emit("cailiao", "running", f"对照公司回填 {len(all_rows)} 条")
    _fill_cailiao_verdicts(all_rows, state.get("company") or {})
    _stamp_pages(all_rows)
    from tender.tiers import stamp_roles as _stamp_roles
    _stamp_roles(all_rows, "格式")
    rows = [r.model_dump() for r in all_rows]
    print(f"  [材料] {mode} {len(packs)} 包 → 原始 {before} 条"
          f" → 去重 {after_dedup} 条 → 落表 {len(rows)} 条", flush=True)
    _emit("cailiao", "done", f"{len(rows)} 条", rows=rows)
    return {
        "cailiao": rows,
        "dropped": {"cailiao": dropped},
        "degraded": {"cailiao": []},
    }


def node_kongwei(state: CheckState) -> dict:
    """格式章里要交的表和函：只留名称，以及原文是否写了实质性格式。"""
    print("  [表单] 检索投标文件格式，并调用模型", flush=True)
    _emit("kongwei", "running", "检索要交的表和函")
    types = ["format"]
    if required_types_present(state["index"].sections, types):
        print("  [表单] 未切到投标文件格式章", flush=True)
        rows = [{
            "form": "人工看：未切到投标文件格式章",
            "note": "",
            "refs": [],
        }]
        _emit("kongwei", "done", "未切到投标文件格式章", rows=rows)
        return {"kongwei": rows}
    hits = state["index"].search("投标函 开标一览表 偏离表 声明函 实质性格式", types, k=_topk(8))
    extra = "每行只写一张表或一份函的名称。原文写了实质性格式的，note 写「实质性格式」，否则 note 留空。不要写表内空格、单价、数量。"
    table = _extract(KongweiTable, "你在抽取投标文件里要交的表和函。", hits, extra)
    rows = [r.model_dump() for r in table.rows]
    print(f"  [表单] {len(rows)} 条", flush=True)
    _emit("kongwei", "done", f"{len(rows)} 条", rows=rows)
    return {
        "kongwei": rows,
        "dropped": {"kongwei": table.dropped_rows},
        "degraded": {"kongwei": table.degraded_rows},
    }


# 与 eval/metrics/time_scan.py 同一套字面形态。邀请书、须知全收；评标章只收解密、开标。
_TIME_DATE = re.compile(
    r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日"
    r"|\d{4}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{1,2}"
    r"|\d{1,2}\s*月\s*\d{1,2}\s*日"
)
_TIME_CLOCK = re.compile(r"\d{1,2}\s*[:：]\s*\d{2}")
_TIME_DURATION = re.compile(
    r"\d+\s*个?\s*(?:日历)?(?:工作)?(?:日|天)(?:前|内|以上|以内|之内)"
    r"|\d+\s*个?\s*(?:工作)?月(?:\s*内)?"
    r"|\d+\s*(?:个)?\s*小时(?:\s*内)?"
    r"|\d+\s*(?:个)?\s*分钟(?:\s*内)?"
)
# 「90日历天 / 90日 / 90天」没有「内」，只在有效期旁边收。
_TIME_VALIDITY = re.compile(r"\d+\s*个?\s*(?:日历)?(?:工作)?(?:日|天)")
_TIME_CONTEXT = re.compile(
    r"截止|开标|递交|提交|质疑|澄清|获取|报名|保证金|有效期"
    r"|之前|前|起算|日历天|工作日内|顺延|答复"
)
_TIME_NOISE = re.compile(r"业绩|近三?年|类似工程|编制时间|印发|版本|生效日期|成立于|注册于")
_TIME_SCORE_KEEP = re.compile(r"解密|开标")
_TIME_WINDOW = 40


def _time_hits_in(chunks: list[dict], seen: set, *, score_only: bool) -> list[dict]:
    """从条款里收日期、时刻、期限短句。履约期在送模型前丢掉。"""
    from tender.report_assemble import is_performance_time

    hits = []
    for chunk in chunks or []:
        flat = re.sub(r"\s+", " ", chunk.get("text") or "")
        if score_only and not _TIME_SCORE_KEEP.search(flat):
            continue
        patterns = (_TIME_DATE, _TIME_CLOCK, _TIME_DURATION, _TIME_VALIDITY)
        for pattern in patterns:
            for m in pattern.finditer(flat):
                start = max(0, m.start() - _TIME_WINDOW)
                end = min(len(flat), m.end() + _TIME_WINDOW)
                ctx = flat[start:end].strip()
                if pattern is _TIME_VALIDITY and "有效期" not in ctx:
                    continue
                if pattern is not _TIME_VALIDITY and not _TIME_CONTEXT.search(ctx):
                    continue
                if _TIME_NOISE.search(ctx):
                    continue
                if score_only and not _TIME_SCORE_KEEP.search(ctx):
                    continue
                match = re.sub(r"\s+", "", m.group())
                if is_performance_time({"name": ctx, "when": match}):
                    continue
                # 同一窗口里日期和时刻会各中一次，短句只留一条。
                key = (chunk.get("page"), ctx)
                if key in seen:
                    continue
                seen.add(key)
                hits.append({
                    "text": ctx,
                    "page": chunk.get("page"),
                    "section_title": chunk.get("section_title") or "",
                    "bbox": list(chunk.get("bbox") or []),
                    "section_type": chunk.get("section_type"),
                })
    return hits


def _shijian_hits(index: TenderIndex) -> list[dict]:
    """邀请书和须知里的时间短句，外加评标章里的解密、开标。"""
    seen: set = set()
    hits = []
    for typ in ("invite", "notice"):
        store = index.stores.get(typ)
        if store is None:
            continue
        hits.extend(_time_hits_in(store.chunks or [], seen, score_only=False))
    store = index.stores.get("score")
    if store is not None:
        hits.extend(_time_hits_in(store.chunks or [], seen, score_only=True))
    hits.sort(key=lambda h: h.get("page") or 0)
    return hits


def node_shijian(state: CheckState) -> dict:
    """时间节点。正则收齐后再命名一次，不检索。"""
    print("  [时间] 正则收时间节点，并调用模型", flush=True)
    _emit("shijian", "running", "正则收时间节点")
    hits = _shijian_hits(state["index"])
    print(f"  [时间] 正则 {len(hits)} 条", flush=True)
    if not hits:
        _emit("shijian", "done", "0 条", shijian=[])
        return {
            "shijian": [],
            "dropped": {"shijian": []},
            "degraded": {"shijian": []},
        }
    shijian = _extract(
        ShijianTable,
        "你在抽取投标阶段的时间节点。下面每条都是正则命中的短句。"
        "只要截止、开标、有效期、解密、质疑、获取文件。"
        "履约期、工期、服务期、中标后的公告、询问、投诉、保证金退还、合同签订不要。"
        "短句里没有的类型不要补行，不要写「人工看」占位。",
        hits,
    )
    from tender.tiers import stamp_roles as _stamp_roles
    from tender.report_assemble import is_performance_time
    _stamp_roles(shijian.rows, "期限")
    rows = []
    for row in shijian.rows:
        item = row.model_dump()
        if is_performance_time(item):
            continue
        rows.append(item)
    print(f"  [时间] {len(rows)} 条", flush=True)
    _emit("shijian", "done", f"{len(rows)} 条", shijian=rows)
    return {
        "shijian": rows,
        "dropped": {"shijian": shijian.dropped_rows},
        "degraded": {"shijian": shijian.degraded_rows},
    }


def node_hetong(state: CheckState) -> dict:
    """中标后履约保证金。和废标分开，避免履约金进废标表。"""
    print("  [合同] 调用模型", flush=True)
    _emit("hetong", "running", "抽取履约保证金")
    hits = state["index"].search(
        "履约保证金 比例 形式 保函 支付 验收",
        ["contract", "format"],
        k=_topk(8),
    )
    hetong = _extract(
        HetongTable,
        "你在抽取中标后的履约保证金，写明比例或形式，并给出页码。"
        "支付、验收最多各留一条。违约金和更换总监不要抽。"
        "履约保证金不是投标保证金，不要和废标表混。",
        hits,
    )
    from tender.tiers import stamp_roles as _stamp_roles
    _stamp_roles(hetong.rows, "条款")
    rows = [r.model_dump() for r in hetong.rows]
    print(f"  [合同] {len(rows)} 条", flush=True)
    _emit("hetong", "done", f"{len(rows)} 条", hetong=rows)
    return {
        "hetong": rows,
        "dropped": {"hetong": hetong.dropped_rows},
        "degraded": {"hetong": hetong.degraded_rows},
    }


def node_aux(state: CheckState) -> dict:
    """辅助表：时间 + 合同。v1 走这里，顺序与拆分前一致。"""
    _emit("aux", "running", "抽取时间节点")
    a = node_shijian(state)
    _emit("aux", "running", "抽取合同要点")
    b = node_hetong(state)
    _emit(
        "aux",
        "done",
        f"时间 {len(a['shijian'])} 条，合同 {len(b['hetong'])} 条",
        shijian=a["shijian"],
        hetong=b["hetong"],
    )
    return {
        "shijian": a["shijian"],
        "hetong": b["hetong"],
        "dropped": _merge_dict(a.get("dropped") or {}, b.get("dropped") or {}),
        "degraded": _merge_dict(a.get("degraded") or {}, b.get("degraded") or {}),
    }


def build_graph():
    """四个固定节点加辅助表，顺序执行。"""
    g = StateGraph(CheckState)
    g.add_node("feibiao", node_feibiao)
    g.add_node("pingfen", node_pingfen)
    g.add_node("cailiao", node_cailiao)
    g.add_node("kongwei", node_kongwei)
    g.add_node("aux", node_aux)
    g.add_edge(START, "feibiao")
    g.add_edge("feibiao", "pingfen")
    g.add_edge("pingfen", "cailiao")
    g.add_edge("cailiao", "kongwei")
    g.add_edge("kongwei", "aux")
    g.add_edge("aux", END)
    return g.compile()


def run_check(pdf_path, company_path, on_progress=None) -> dict:
    """解析、切章、建库、跑四步，返回表数据。建库走 parse_stage，与 v2 同一条路。"""
    token = _progress_cb.set(on_progress) if on_progress is not None else None
    try:
        return _run_check(pdf_path, company_path, reuse_index=False)
    finally:
        if token is not None:
            _progress_cb.reset(token)


def run_check_saved(pdf_path, company_path, on_progress=None) -> dict:
    """载入已有向量库，只跑四步出表。建库同样走 parse_stage。"""
    token = _progress_cb.set(on_progress) if on_progress is not None else None
    try:
        return _run_check(pdf_path, company_path, reuse_index=True)
    finally:
        if token is not None:
            _progress_cb.reset(token)


def _run_check(pdf_path, company_path, reuse_index: bool = False) -> dict:
    """v1 出表仍走五节点；解析/切章/抽表/建索引只走 parse_stage。"""
    from tender.stages.parse_stage import run as parse_run

    print(f"{'载入已有向量库' if reuse_index else '1/4 解析'} {pdf_path}", flush=True)
    doc, index, page_texts_list = parse_run(pdf_path, reuse_index=reuse_index)
    sections = index.sections
    for sec in sections:
        label = TYPE_LABEL.get(sec["type"], sec["type"])
        print(f"    {label}  {sec['title']}  p.{sec['start_page']}-{sec['end_page']}", flush=True)
    company = load_company(company_path)
    _emit(
        "index",
        "done",
        "已载入已有向量库" if reuse_index else "索引建完",
        index=index,
        company=company,
        pdf_path=str(Path(pdf_path).resolve()),
    )
    print("调用模型出表", flush=True)
    graph = build_graph()
    out = graph.invoke({
        "pdf_path": str(pdf_path),
        "company": company,
        "index": index,
    })
    return {
        "pdf_path": str(Path(pdf_path).resolve()),
        "company": company,
        "sections": sections,
        "missing": out.get("missing") or [],
        "feibiao": out.get("feibiao") or [],
        "pingfen": out.get("pingfen") or [],
        "cailiao": out.get("cailiao") or [],
        "kongwei": out.get("kongwei") or [],
        "shijian": out.get("shijian") or [],
        "hetong": out.get("hetong") or [],
        "dropped": out.get("dropped") or {},
        "degraded": out.get("degraded") or {},
        "index": index,
        "pages": [],
        "page_texts": page_texts_list,
        "page_count": doc.page_count,
    }


def _pages(row) -> str:
    """把 refs 的页码拼成 `[p4,17]`；没有就空。"""
    pages = [r.get("page") for r in (row.get("refs") or []) if r.get("page")]
    if not pages:
        return ""
    uniq = sorted(set(pages))
    return "  [p" + ",".join(str(x) for x in uniq) + "]"


def _cut(s, n: int = 64) -> str:
    s = str(s or "").replace("\n", " ").strip()
    return s if len(s) <= n else s[:n] + "…"


def _render_legacy(result: dict) -> str:
    """旧六块文本。仅 TENDER_REPORT=legacy 时使用。"""
    fb = result.get("feibiao") or []
    cai = result.get("cailiao") or []
    pf = result.get("pingfen") or []
    sj = result.get("shijian") or []
    ht = result.get("hetong") or []
    kw = result.get("kongwei") or []

    hard = [r for r in fb if (r.get("tier") or "") == "必废"]
    hard_q = [r for r in hard if (r.get("kind") or "") == "资格门槛"]
    confirm = [r for r in fb if (r.get("tier") or "") == "需确认"]
    done = [r for r in fb if (r.get("tier") or "") == "已满足"]
    minor = [r for r in fb if (r.get("tier") or "") in ("非投标人", "其他")]

    lines = ["【结论】"]
    lines.append(f"  硬伤 {len(hard)} 项" + (f"（资格门槛 {len(hard_q)} 项）" if hard_q else ""))
    lines.append(f"  需人工确认 {len(confirm)} 项 · 已满足 {len(done)} 项 · 其他 {len(minor)} 项")
    deadline = next((r for r in sj if "截止" in str(r.get("name") or "")), None)
    if deadline:
        lines.append(f"  投标截止 {_cut(deadline.get('when'), 40)}{_pages(deadline)}")
    if result.get("missing"):
        lines.append("  缺失章节：" + "、".join(result["missing"]))

    # ① 资格检查
    q_rows = [r for r in fb if (r.get("kind") or "") == "资格门槛"]
    lines.append(f"\n① 资格检查 {len(q_rows)} 条")
    for r in q_rows:
        tier = r.get("tier") or ""
        lines.append(f"    [{tier}] {r.get('verdict')} | {_cut(r.get('condition'), 58)}{_pages(r)}")
    if not q_rows:
        lines.append("    （未抽取到资格门槛条目）")

    # ② 废标检查
    bad = [r for r in fb if (r.get("kind") or "") != "资格门槛"]
    order = {"必废": 0, "需确认": 1, "非投标人": 2, "已满足": 3, "其他": 4}
    bad.sort(key=lambda r: order.get(r.get("tier") or "", 9))
    lines.append(f"\n② 废标检查 {len(bad)} 条（按确定性排序）")
    for r in bad:
        cond = str(r.get("condition") or "")
        # 条件原文已经带 ★/▲ 时不再补前缀，避免「★ ▲xxx」
        star = " ★" if r.get("star") and not cond.strip().startswith(("★", "▲")) else ""
        lines.append(f"    [{r.get('tier') or '?'}]{star} {_cut(r.get('condition'), 58)}{_pages(r)}")
    if not bad:
        lines.append("    （未抽取到无效情形）")

    # ③ 提交材料（空位并入「需填表」一行）
    lines.append(f"\n③ 提交材料 {len(cai)} 条")
    for r in cai:
        lines.append(f"    [{r.get('verdict')}] {_cut(r.get('material'), 52)}{_pages(r)}")
    if kw:
        forms = [_cut(r.get("form"), 18) for r in kw if r.get("form")]
        if forms:
            lines.append(f"    [需填表] {'、'.join(forms)}（格式章空表，点进去看模板）")

    # ④ 评分标准
    total = sum(i for i in (_num(r.get("score")) for r in pf) if i)
    labels = "、".join(sorted({str(r.get("category") or "").strip() for r in pf if str(r.get("category") or "").strip()}))
    tail = f"（本表可见分项合计 {total:g} 分" + (f"；分类：{labels}" if labels else "") + "）" if total else ""
    lines.append(f"\n④ 评分标准 {len(pf)} 条{tail}")
    for r in pf:
        est = r.get("estimate")
        tail = f"  ← 估 {est}" if est else ""
        lines.append(f"    {_cut(r.get('item'), 34):<34} {str(r.get('score') or ''):>6}"
                     f"  {_cut(r.get('standard'), 40)}{_pages(r)}{tail}")

    # ⑤ 时间节点
    lines.append(f"\n⑤ 时间节点 {len(sj)} 条")
    for r in sj:
        lines.append(f"    {_cut(r.get('when'), 40):<40} {_cut(r.get('name'), 24)}{_pages(r)}")

    # ⑥ 合同要点
    lines.append(f"\n⑥ 合同要点 {len(ht)} 条")
    for r in ht:
        lines.append(f"    {_cut(r.get('item'), 20):<20} {_cut(r.get('content'), 56)}{_pages(r)}")

    # 附加：前附表 + 事项卡
    try:
        from tender import report_extras
        lines.extend(report_extras.render(report_extras.collect(result.get("index"))))
    except Exception as exc:                      # 附加信息失败不影响主输出
        lines.append(f"\n[附加信息] 生成失败：{exc}")

    # 附录：章节与丢弃统计
    lines.append("\n【附录】章节")
    for s in result.get("sections") or []:
        label = TYPE_LABEL.get(s["type"], s["type"])
        lines.append(f"  {label}  {s['title']}  p.{s['start_page']}-{s['end_page']}")
    dropped = result.get("dropped") or {}
    degraded = result.get("degraded") or {}
    for key in dropped:
        n_drop = len(dropped.get(key) or [])
        n_deg = len(degraded.get(key) or [])
        if n_drop or n_deg:
            lines.append(f"  [{key}] 丢弃空行 {n_drop} 条，缺字段降级 {n_deg} 条（明细见 tables.json）")
    return "\n".join(lines)


def _num(s):
    """把 "30" / "30 分" / "4分" 取成数字，取不到返回 0。"""
    import re as _re
    m = _re.search(r"\d+(?:\.\d+)?", str(s or ""))
    return float(m.group(0)) if m else 0.0


def render_tables(result: dict) -> str:
    """默认打新形态。环境变量 TENDER_REPORT=legacy 时仍打旧六块。"""
    if os.environ.get("TENDER_REPORT") == "legacy":
        return _render_legacy(result)
    from tender.report_assemble import assemble, render_report
    return render_report(assemble(result))


def print_tables(result: dict) -> None:
    """把核对结果打到终端。"""
    print(render_tables(result))
