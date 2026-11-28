"""
固定四步核对：门槛与废标、评分标准、证明文件、表单，外加关键时间和中标后合同。

检索范围写死在节点里，模型不能改去搜哪一章。
节点直接写出页面用的行，不再经过一层装配。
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
    BiaodanTable,
    HetongTable,
    MenkanRow,
    MenkanTable,
    PingfenTable,
    Ref,
    ShijianTable,
    ZhengmingRow,
    ZhengmingTable,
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


def _merge_section(left: dict, right: dict) -> dict:
    """两段各写各的子列表，后写的段补进来，不盖掉先写的那段。"""
    out = dict(left or {})
    out.update(right or {})
    return out


class CheckState(TypedDict, total=False):
    pdf_path: str
    company: dict
    index: TenderIndex
    missing: list
    门槛与废标: dict
    评分标准: list
    应交清单: Annotated[dict, _merge_section]
    关键时间: list
    中标后合同: list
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
    """条件原文 → MenkanRow；需要时 match_back 写 refs。"""
    rows = []
    for c in conds:
        refs = []
        if do_match:
            hit = _match_back(c, pack)
            if hit is not None:
                chunk = _as_hit_chunk(hit)
                label = chunk.get("number") or chunk.get("clause_id") or ""
                refs = [_ref_from_hit(chunk, label)]
        rows.append(MenkanRow(条件=c, company="", 判定="人工看", refs=refs))
    return rows


def _fill_feibiao_verdicts(rows: list, company: dict) -> None:
    """第二阶段：对照 company 填 company/verdict；不改 condition，不增删行。"""
    if not rows:
        return
    company_yaml = yaml.safe_dump(company or {}, allow_unicode=True)
    batch = 30
    for start in range(0, len(rows), batch):
        chunk = rows[start:start + batch]
        lines = [f"{i}. {r.条件}" for i, r in enumerate(chunk, start=1)]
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
                r.判定 = v


def _stamp_pages(rows: list) -> None:
    """没页码的行改成人工看。"""
    for row in rows:
        if hasattr(row, "判定") and row.判定:
            row.判定 = force_manual_if_no_page(row.refs, row.判定)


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


def menkan_mode() -> str:
    """当前门槛与废标召回叶子。默认 scan_matchback_hint（B2）。"""
    raw = (os.getenv("TENDER_MENKAN") or "").strip().lower()
    if raw in _FEIBIAO_MODES:
        return raw
    if os.getenv("TENDER_MENKAN_SCAN") == "0":
        return "retrieve"
    return "scan_matchback_hint"


#: 材料召回。默认与废标 B2 同形：全扫 + 回链 + 提示词。不带 hybrid 提示包。
_CAILIAO_MODES = (
    "retrieve",
    "scan",
    "scan_matchback",
    "scan_matchback_hint",
)


def zhengming_mode() -> str:
    """当前证明文件召回叶子。默认 scan_matchback_hint。"""
    raw = (os.getenv("TENDER_ZHENGMING") or "").strip().lower()
    if raw in _CAILIAO_MODES:
        return raw
    if os.getenv("TENDER_ZHENGMING_SCAN") == "0":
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
    """用条件回链条款；命中则用代码写的 refs 覆盖模型页码。

    匹配失败时**保留**模型 refs（全扫偶发改写导致对不上原文）——
    旧逻辑清空 refs 只会制造无页「人工看」，对门禁/定位没有好处。
    """
    for r in rows:
        hit = _match_back(getattr(r, "条件", "") or "", pack)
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
        cond_key = _norm_feibiao(r.条件 or "")[:32]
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
    """后果词检查用全文：条件 + 备注 + 各 refs 原文（回链后后果常在 refs）。"""
    parts = [getattr(row, "条件", "") or "", getattr(row, "备注", "") or ""]
    for ref in getattr(row, "refs", None) or []:
        parts.append(getattr(ref, "text", "") or "")
    return " ".join(parts)


def _row_text_for_bond_filter(row) -> tuple[str, str]:
    """统一取 (全文, 判定)，兼容 MenkanRow 与 raw dict。"""
    if isinstance(row, dict):
        parts = [str(row.get(k) or "") for k in ("条件", "备注", "company")]
        for ref in row.get("refs") or []:
            if isinstance(ref, dict):
                parts.append(str(ref.get("text") or ""))
        return "；".join(parts), str(row.get("判定") or "")
    return _feibiao_row_blob(row), str(getattr(row, "判定", "") or "")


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


def _join_note(*parts: str) -> str:
    seen = []
    for part in parts:
        text = str(part or "").strip()
        if text and text not in seen:
            seen.append(text)
    return "；".join(seen)


def _refs_dump(row) -> list:
    out = []
    for ref in getattr(row, "refs", None) or []:
        out.append(ref.model_dump() if hasattr(ref, "model_dump") else dict(ref))
    return out


def _page_nums(refs) -> list[int]:
    pages = []
    for ref in refs or []:
        page = ref.get("page") if isinstance(ref, dict) else getattr(ref, "page", None)
        if isinstance(page, int):
            pages.append(page)
    return sorted(set(pages))


def _sort_public(rows: list[dict]) -> list[dict]:
    """同一分组按最小页码从小到大。没有页码的放最后。"""
    def key(pair: tuple[int, dict]) -> tuple:
        index, row = pair
        pages = row.get("页") or []
        page = pages[0] if pages else 10**9
        return (page, index)

    ordered = []
    for _, row in sorted(enumerate(rows), key=key):
        refs = row.get("refs")
        if isinstance(refs, list) and len(refs) > 1:
            row["refs"] = sorted(
                refs,
                key=lambda ref: ref.get("page") if isinstance(ref, dict) and isinstance(ref.get("page"), int) else 10**9,
            )
            row["页"] = _page_nums(row["refs"])
        ordered.append(row)
    return ordered


def _menkan_public(row) -> dict | None:
    cond = str(getattr(row, "条件", "") or "").strip()
    if not cond:
        return None
    kind = str(getattr(row, "kind", "") or "")
    return {
        "分组": "资格门槛" if kind == "资格门槛" else "废标检查",
        "条件": cond,
        "判定": str(getattr(row, "判定", "") or "人工看"),
        "页": _page_nums(_refs_dump(row)),
        "备注": _join_note(getattr(row, "company", ""), getattr(row, "备注", "")),
        "档": str(getattr(row, "tier", "") or ""),
        "星标": bool(getattr(row, "star", False)),
        "refs": _refs_dump(row),
    }


def _split_menkan(rows) -> dict:
    qualify, invalid = [], []
    for row in rows:
        item = _menkan_public(row)
        if not item:
            continue
        if item["分组"] == "资格门槛":
            qualify.append(item)
        else:
            invalid.append(item)
    return {"资格门槛": _sort_public(qualify), "废标检查": _sort_public(invalid)}


def _pingfen_public(row) -> dict | None:
    item = str(getattr(row, "分项", "") or "").strip()
    if not item:
        return None
    estimate = str(getattr(row, "预估", "") or "").strip()
    nature = str(getattr(row, "性质", "") or "")
    if nature == "主观":
        estimate = "主观分，不预估"
    return {
        "分项": item,
        "分值": str(getattr(row, "分值", "") or "").strip(),
        "标准": str(getattr(row, "标准", "") or "").strip(),
        "预估": estimate,
        "性质": nature,
        "页": _page_nums(_refs_dump(row)),
        "备注": _join_note(getattr(row, "company", ""), getattr(row, "备注", "")),
        "refs": _refs_dump(row),
    }


def node_menkan(state: CheckState) -> dict:
    """门槛与废标：默认 B2=全扫+回链+提示词；B3=再加检索提示包；可回退 retrieve（A）。

    全扫路径：先抽条件（对齐 raw）→ 回链/去噪 → 再对照 company 填判定。
    方案树见 `docs/计划/实验树.md`。格式章刻意不扫（履约保证金模板会串表）。
    """
    mode = menkan_mode()
    do_scan = mode != "retrieve"
    do_match = mode in ("scan_matchback", "scan_matchback_hint", "hybrid_hint_pack")
    do_hint = mode in ("scan_matchback_hint", "hybrid_hint_pack")
    do_hint_pack = mode == "hybrid_hint_pack"

    print(f"  [废标] 模式 {mode}"
          f"（{'全扫' if do_scan else '检索'}"
          f"{'+回链' if do_match else ''}"
          f"{'+提示' if do_hint else ''}"
          f"{'+提示包' if do_hint_pack else ''}）", flush=True)
    _emit("menkan", "running", f"门槛与废标召回 {mode}")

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
            _emit("menkan", "running",
                  f"全扫 {pi}/{len(packs)} 段：累计 {len(all_rows)} 条")

        if do_hint_pack:
            hint_rows, hint_hits, hint_dropped = _extract_hint_pack(
                state["index"], types, do_match=do_match)
            all_rows.extend(hint_rows)
            all_chunks.extend(hint_hits)
            pack_dropped.extend(hint_dropped)
            packs = list(packs) + ([hint_hits] if hint_hits else [])
            print(f"  [废标] 提示包 +{len(hint_rows)} 条（hits {len(hint_hits)}）", flush=True)
            _emit("menkan", "running", f"提示包补 {len(hint_rows)} 条")

        before = len(all_rows)
        all_rows = _dedup_feibiao(all_rows)
        after_dedup = len(all_rows)
        all_rows, no_conseq = _split_by_consequence(all_rows)
        for _r in no_conseq:
            tag = "无后果词·待确认"
            if tag not in (_r.备注 or ""):
                _r.备注 = f"{(_r.备注 or '').strip()} [{tag}]".strip()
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
        _emit("menkan", "running", f"对照公司回填 {len(all_rows)} 条")
        _fill_feibiao_verdicts(all_rows, state.get("company") or {})
    else:
        hits = state["index"].search(_FEIBIAO_HINT_QUERY, types, k=_topk(8))
        table_r = _extract(MenkanTable, "你在抽取废标/资格条件。", hits,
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

    table = MenkanTable(rows=all_rows)
    from tender.tiers import fill as fill_tiers, stamp_menkan_roles
    fill_tiers(table.rows)
    stamp_menkan_roles(table.rows)
    # #region agent log
    try:
        import json as _json
        import time as _time
        from tender.tiers import QUALIFY as _QUAL
        _tagged = []
        for _r in table.rows:
            if "无后果词" not in (_r.备注 or ""):
                continue
            _blob = (_r.条件 or "") + " " + " ".join(
                getattr(_x, "text", "") or "" for _x in (_r.refs or []))
            _tagged.append({
                "cond": (_r.条件 or "")[:48],
                "kind": _r.kind,
                "tier": _r.tier,
                "qualify": [w for w in _QUAL if w in _blob],
            })
        with open("/Users/ning/Desktop/tender-lint/.cursor/debug-e98fce.log", "a", encoding="utf-8") as _f:
            _f.write(_json.dumps({
                "sessionId": "e98fce",
                "hypothesisId": "A-B",
                "location": "workflow.py:node_menkan",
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
            table.rows.insert(0, MenkanRow(
                条件="带 ★ 的实质性条款（正则命中，待确认是否不满足即无效）",
                company="需逐条人工看",
                判定="人工看",
                star=True,
                refs=[_ref_from_hit(h, "★")],
            ))
            break
    table.rows.sort(key=lambda r: (not r.star, r.判定 != "不满足"))
    _stamp_pages(table.rows)
    block = _split_menkan(table.rows)
    n_rows = len(block["资格门槛"]) + len(block["废标检查"])
    print(f"  [废标] {mode} {len(packs)} 包 → 原始 {before} 条"
          f" → 去重 {after_dedup} 条（合并 {before - after_dedup}）"
          f" → 落表 {n_rows} 条（标无后果词 {len(no_conseq)}）", flush=True)
    _emit("menkan", "done",
          f"{n_rows} 条（{mode} {len(packs)} 包，标无后果词 {len(no_conseq)}）",
          report={"门槛与废标": block}, missing=miss)
    return {
        "门槛与废标": block,
        "missing": miss,
        "dropped": {"门槛与废标": pack_dropped},
        "degraded": {"门槛与废标": table.degraded_rows},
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
    seen = {r.分项[:12] for r in existing if getattr(r, "分项", "")}
    extra = []
    for r in incoming:
        if not r.分项:
            continue
        if r.分项[:12] in seen:
            continue
        if any(r.分项[:12] in s[:12] or s[:12] in r.分项[:12] for s in seen):
            continue
        extra.append(r)
        seen.add(r.分项[:12])
    return extra


def node_pingfen(state: CheckState) -> dict:
    """评分：表抽行；没表时打包评标章。表外公式只靠符号扫描。"""
    print("  [评分] 抽取评分项，并调用模型", flush=True)
    _emit("pingfen", "running", "抽取评分项")
    types = ["score"]
    if required_types_present(state["index"].sections, types):
        print("  [评分] 未切到评标章", flush=True)
        rows = [{
            "分项": "人工看：未切到评标章",
            "分值": "",
            "标准": "",
            "预估": "",
            "性质": "",
            "页": [],
            "备注": "",
            "refs": [],
        }]
        _emit("pingfen", "done", "未切到评标章", report={"评分标准": rows})
        return {"评分标准": rows}
    extra = "公司情况：\n" + yaml.safe_dump(state["company"], allow_unicode=True)
    extra += "\n抽出评分项、分值、标准；能对照公司材料的写上预估，主观分写「主观分，不预估」。"
    # 评分表普遍是两级的：「标准分」下面分「分项 / 合计」。不分清就会把
    # 「合计 10 分」当成单项分值——三条各 10 分，加起来 30 分。
    extra += ("\n表可能有两级表头（例如「标准分」下面分「分项」和「合计」）。"
              "「分项」是这一项的分值，「合计」是本类几项之和——分值填这一项，不要填合计。")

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
    payload = _sort_public([item for item in (_pingfen_public(r) for r in rows) if item])
    subj = sum(1 for r in payload if r.get("性质") == "主观")
    print(f"  [评分] {len(payload)} 条（主观 {subj} 条不预估）", flush=True)
    _emit("pingfen", "done", f"{len(payload)} 条", report={"评分标准": payload})
    return {
        "评分标准": payload,
        "dropped": {"评分标准": dropped},
        "degraded": {"评分标准": degraded},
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
    """名称 → ZhengmingRow；需要时按名称回链 refs。"""
    rows = []
    for name in names:
        refs = []
        if do_match:
            hit = _match_material(name, pack)
            if hit is not None:
                chunk = _as_hit_chunk(hit)
                label = chunk.get("number") or chunk.get("clause_id") or ""
                refs = [_ref_from_hit(chunk, label)]
        rows.append(ZhengmingRow(名称=name, company="", 判定="人工看", refs=refs))
    return rows


def _dedup_cailiao(rows: list) -> list:
    """跨包去重：同名合并 refs；只多了括号说明的并进短名。"""
    seen: dict[str, ZhengmingRow] = {}
    out = []
    for r in rows:
        key = _norm_feibiao(r.名称 or "")
        if not key:
            continue
        if key in seen:
            _merge_cailiao_refs(seen[key], r)
            continue
        seen[key] = r
        out.append(r)
    out.sort(key=lambda r: len(_norm_feibiao(r.名称 or "")))
    kept: list[ZhengmingRow] = []
    for r in out:
        key = _norm_feibiao(r.名称 or "")
        host = next((
            k for k in kept
            if _paren_extension(_norm_feibiao(k.名称 or ""), key)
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
    parts = [getattr(row, "名称", "") or "", getattr(row, "备注", "") or ""]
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
            line = f"{i}. {r.名称}"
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
                r.判定 = v
    _stamp_uncharged_bid_bond(rows)


def _stamp_uncharged_bid_bond(rows: list) -> None:
    """原文写明不收取投标保证金时，不因 deposit_ready=false 判成要交。"""
    for r in rows:
        if "投标保证金" not in (getattr(r, "名称", "") or ""):
            continue
        if any(w in _cailiao_bond_text(r) for w in ("不收取", "无需缴纳", "无须缴纳", "免交")):
            r.判定 = "无须提供"


def _zhengming_public(rows) -> list[dict]:
    out = []
    for row in rows:
        name = str(getattr(row, "名称", "") or "").strip()
        if not name:
            continue
        out.append({
            "类型": "证明文件",
            "名称": name,
            "判定": str(getattr(row, "判定", "") or "人工看"),
            "页": _page_nums(_refs_dump(row)),
            "备注": _join_note(getattr(row, "company", ""), getattr(row, "备注", "")),
            "refs": _refs_dump(row),
        })
    return _sort_public(out)


def node_zhengming(state: CheckState) -> dict:
    """证明文件：默认全扫+回链+提示词；TENDER_ZHENGMING=retrieve 走检索。

    章范围不变：须知、资格、格式。全扫先抽名称，再对照公司。
    表单名仍由 node_biaodan 抽，这里不要开标一览表、投标函。
    """
    mode = zhengming_mode()
    do_scan = mode != "retrieve"
    do_match = mode in ("scan_matchback", "scan_matchback_hint")
    do_hint = mode == "scan_matchback_hint"
    types = ["notice", "qualify", "format"]

    if not do_scan:
        print("  [材料] 检索须知、资格、格式，并调用模型", flush=True)
        _emit("zhengming", "running", "检索须知、资格、格式")
        hits = state["index"].search(
            "应提供 证明 证书 营业执照 保证金 授权委托 声明函", types, k=_topk(8))
        extra = "公司情况：\n" + yaml.safe_dump(state["company"], allow_unicode=True)
        extra += "\n列出必须提交的证明材料，对照公司有没有。代理机构代查的标「无须提供」。"
        table = _extract(ZhengmingTable, "你在抽取投标须提交的材料。", hits, extra)
        _stamp_pages(table.rows)
        from tender.tiers import stamp_roles as _stamp_roles
        _stamp_roles(table.rows, "格式")
        rows = _zhengming_public(table.rows)
        print(f"  [材料] {len(rows)} 条", flush=True)
        _emit("zhengming", "done", f"{len(rows)} 条", report={"应交清单": {"证明文件": rows}})
        return {
            "应交清单": {"证明文件": rows},
            "dropped": {"证明文件": table.dropped_rows},
            "degraded": {"证明文件": table.degraded_rows},
        }

    print(f"  [材料] 模式 {mode}"
          f"（全扫{'+回链' if do_match else ''}{'+提示' if do_hint else ''}）", flush=True)
    _emit("zhengming", "running", f"证明文件召回 {mode}")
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
        _emit("zhengming", "running", f"全扫 {pi}/{len(packs)} 段：累计 {len(all_rows)} 条")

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
    _emit("zhengming", "running", f"对照公司回填 {len(all_rows)} 条")
    _fill_cailiao_verdicts(all_rows, state.get("company") or {})
    _stamp_pages(all_rows)
    from tender.tiers import stamp_roles as _stamp_roles
    _stamp_roles(all_rows, "格式")
    rows = _zhengming_public(all_rows)
    print(f"  [材料] {mode} {len(packs)} 包 → 原始 {before} 条"
          f" → 去重 {after_dedup} 条 → 落表 {len(rows)} 条", flush=True)
    _emit("zhengming", "done", f"{len(rows)} 条", report={"应交清单": {"证明文件": rows}})
    return {
        "应交清单": {"证明文件": rows},
        "dropped": {"证明文件": dropped},
        "degraded": {"证明文件": []},
    }


_FORM_MUST = ("实质性", "必须提供", "否则无效", "投标无效", "作无效")


def _company_true(company: dict, key: str) -> bool:
    """公司字段为真才算对得上。没有这个字段、或写了否，都算对不上。"""
    if not isinstance(company, dict):
        return False
    value = company.get(key)
    if value is True:
        return True
    if isinstance(value, str):
        text = value.strip()
        return bool(text) and text not in ("否", "无", "false", "False")
    return False


def _form_blob(row) -> str:
    parts = [str(getattr(row, "名称", "") or ""), str(getattr(row, "备注", "") or "")]
    for ref in getattr(row, "refs", None) or []:
        parts.append(str(getattr(ref, "text", "") or ""))
    return "\n".join(parts)


def _form_verdict(row, company: dict) -> str:
    """表单判定。条件对不上优先于「必须提供」，避免联合体协议被写成要交。"""
    name = str(getattr(row, "名称", "") or "")
    blob = _form_blob(row)
    if any(word in name for word in ("质疑函", "投诉书")):
        return "无须提供"
    if "联合体" in name and ("协议" in name or "声明" in name):
        if not _company_true(company, "joint_venture"):
            return "无须提供"
    if any(word in name for word in ("授权委托", "委托书", "委托代理人")):
        if not _company_true(company, "agent"):
            return "无须提供"
    if any(word in blob for word in _FORM_MUST):
        return "要交"
    return "人工看"


def _biaodan_public(rows, company: dict) -> list[dict]:
    """一行一张表。格式看备注里有没有「实质性」，不再按格子合并。"""
    out = []
    for row in rows:
        name = str(getattr(row, "名称", "") or "").strip()
        if not name:
            continue
        note = str(getattr(row, "备注", "") or "").strip()
        forced = "实质性" in (name + note)
        if note.startswith("缺字段") or note in ("实质性格式", "实质性"):
            note = ""
        out.append({
            "类型": "表单/函",
            "名称": name,
            "格式": "格式强制" if forced else "普通格式",
            "判定": _form_verdict(row, company),
            "页": _page_nums(_refs_dump(row)),
            "备注": note,
            "refs": _refs_dump(row),
        })
    bad = [str(item.get("名称") or "") for item in out if item.get("判定") in ("满足", "不满足")]
    if bad:
        raise AssertionError("表单不得对照 company：" + "、".join(bad))
    return _sort_public(out)


def node_biaodan(state: CheckState) -> dict:
    """格式章里要交的表和函：只留名称，以及原文是否写了实质性格式。"""
    print("  [表单] 检索投标文件格式，并调用模型", flush=True)
    _emit("biaodan", "running", "检索要交的表和函")
    types = ["format"]
    company = state.get("company") or {}
    if required_types_present(state["index"].sections, types):
        print("  [表单] 未切到投标文件格式章", flush=True)
        rows = _sort_public([{
            "类型": "表单/函",
            "名称": "人工看：未切到投标文件格式章",
            "格式": "普通格式",
            "判定": "人工看",
            "页": [],
            "备注": "",
            "refs": [],
        }])
        _emit("biaodan", "done", "未切到投标文件格式章", report={"应交清单": {"表单": rows}})
        return {"应交清单": {"表单": rows}}
    hits = state["index"].search("投标函 开标一览表 偏离表 声明函 实质性格式", types, k=_topk(8))
    extra = "每行只写一张表或一份函的名称。原文写了实质性格式的，备注写「实质性格式」，否则备注留空。不要写表内空格、单价、数量。"
    table = _extract(BiaodanTable, "你在抽取投标文件里要交的表和函。", hits, extra)
    rows = _biaodan_public(table.rows, company)
    print(f"  [表单] {len(rows)} 条", flush=True)
    _emit("biaodan", "done", f"{len(rows)} 条", report={"应交清单": {"表单": rows}})
    return {
        "应交清单": {"表单": rows},
        "dropped": {"表单": table.dropped_rows},
        "degraded": {"表单": table.degraded_rows},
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


_BID_TIME = ("截止", "开标", "有效期", "解密", "质疑", "获取", "递交", "投标", "公告", "澄清")
_PERF_TIME = ("履约期", "工期", "服务期", "质保", "缺陷责任", "验收后", "开工后", "竣工后")
_AFTER_AWARD = ("支付", "验收", "开工", "竣工")


def is_performance_time(row: dict) -> bool:
    """明显的履约期、工期、中标后「N 日内」不进关键时间。"""
    name = str(row.get("节点") or "")
    when = str(row.get("时间") or "")
    blob = name + when
    if any(word in name for word in ("履约", "工期", "质保")):
        return True
    if any(word in blob for word in _BID_TIME):
        return False
    if any(word in blob for word in _PERF_TIME):
        return True
    if re.search(r"\d+\s*(个)?(工作)?日内", when) and any(word in name for word in _AFTER_AWARD):
        return True
    return False


def _shijian_public(rows) -> list[dict]:
    out = []
    for row in rows:
        item = row.model_dump() if hasattr(row, "model_dump") else dict(row)
        if is_performance_time(item):
            continue
        name = str(item.get("节点") or "").strip()
        when = str(item.get("时间") or "").strip()
        if not name and not when:
            continue
        refs = item.get("refs") or []
        out.append({
            "节点": name,
            "时间": when,
            "页": _page_nums(refs),
            "备注": str(item.get("备注") or "").strip(),
            "refs": refs,
        })
    return _sort_public(out)


def _hetong_public(rows) -> list[dict]:
    out = []
    for row in rows:
        item = row.model_dump() if hasattr(row, "model_dump") else dict(row)
        name = str(item.get("项") or "").strip()
        content = str(item.get("内容") or "").strip()
        if not name and not content:
            continue
        refs = item.get("refs") or []
        out.append({
            "项": name,
            "内容": content,
            "页": _page_nums(refs),
            "备注": str(item.get("备注") or "").strip(),
            "refs": refs,
        })
    return _sort_public(out)


def _time_hits_in(chunks: list[dict], seen: set, *, score_only: bool) -> list[dict]:
    """从条款里收日期、时刻、期限短句。履约期在送模型前丢掉。"""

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
                if is_performance_time({"节点": ctx, "时间": match}):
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
    """关键时间。正则收齐后再命名一次，不检索。"""
    print("  [时间] 正则收时间节点，并调用模型", flush=True)
    _emit("shijian", "running", "正则收关键时间")
    hits = _shijian_hits(state["index"])
    print(f"  [时间] 正则 {len(hits)} 条", flush=True)
    if not hits:
        _emit("shijian", "done", "0 条", report={"关键时间": []})
        return {
            "关键时间": [],
            "dropped": {"关键时间": []},
            "degraded": {"关键时间": []},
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
    _stamp_roles(shijian.rows, "期限")
    rows = _shijian_public(shijian.rows)
    print(f"  [时间] {len(rows)} 条", flush=True)
    _emit("shijian", "done", f"{len(rows)} 条", report={"关键时间": rows})
    return {
        "关键时间": rows,
        "dropped": {"关键时间": shijian.dropped_rows},
        "degraded": {"关键时间": shijian.degraded_rows},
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
    rows = _hetong_public(hetong.rows)
    print(f"  [合同] {len(rows)} 条", flush=True)
    _emit("hetong", "done", f"{len(rows)} 条", report={"中标后合同": rows})
    return {
        "中标后合同": rows,
        "dropped": {"中标后合同": hetong.dropped_rows},
        "degraded": {"中标后合同": hetong.degraded_rows},
    }


def node_aux(state: CheckState) -> dict:
    """辅助表：时间 + 合同。v1 走这里，顺序与拆分前一致。"""
    _emit("aux", "running", "抽取关键时间")
    a = node_shijian(state)
    _emit("aux", "running", "抽取中标后合同")
    b = node_hetong(state)
    _emit(
        "aux",
        "done",
        f"时间 {len(a['关键时间'])} 条，合同 {len(b['中标后合同'])} 条",
        report={"关键时间": a["关键时间"], "中标后合同": b["中标后合同"]},
    )
    return {
        "关键时间": a["关键时间"],
        "中标后合同": b["中标后合同"],
        "dropped": _merge_dict(a.get("dropped") or {}, b.get("dropped") or {}),
        "degraded": _merge_dict(a.get("degraded") or {}, b.get("degraded") or {}),
    }


def build_graph():
    """四个固定节点加辅助表，顺序执行。"""
    g = StateGraph(CheckState)
    g.add_node("menkan", node_menkan)
    g.add_node("pingfen", node_pingfen)
    g.add_node("zhengming", node_zhengming)
    g.add_node("biaodan", node_biaodan)
    g.add_node("aux", node_aux)
    g.add_edge(START, "menkan")
    g.add_edge("menkan", "pingfen")
    g.add_edge("pingfen", "zhengming")
    g.add_edge("zhengming", "biaodan")
    g.add_edge("biaodan", "aux")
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
        "门槛与废标": out.get("门槛与废标") or {"资格门槛": [], "废标检查": []},
        "评分标准": out.get("评分标准") or [],
        "应交清单": out.get("应交清单") or {"证明文件": [], "表单": []},
        "关键时间": out.get("关键时间") or [],
        "中标后合同": out.get("中标后合同") or [],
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


def _page_text(pages: list) -> str:
    if not pages:
        return ""
    return "  [p" + ",".join(str(page) for page in pages) + "]"


def score_sheets(index) -> list[dict]:
    """索引上的评分表 HTML。解析器里的 kind 仍是 pingfen，那是 PDF 表类型。"""
    sheets = []
    for table in getattr(index, "tables", None) or []:
        if getattr(table, "kind", "") != "pingfen" or not getattr(table, "rows", None):
            continue
        sheets.append({
            "id": table.id,
            "页": list(table.pages or []),
            "html": table.to_html(),
        })
    return sheets


def attach_appendix(report: dict, index, extras: dict | None = None) -> dict:
    """评分表和事项卡不来自六次抽取，索引就绪后挂上。"""
    if extras is None and index is not None:
        from tender.report_extras import collect
        extras = collect(index)
    report["评分表"] = score_sheets(index)
    report["事项卡"] = (extras or {}).get("matter")
    return report


def render_report(report: dict) -> str:
    """把报告打成纯文本。"""
    lines = []
    gate = report.get("门槛与废标") or {}
    qualify = gate.get("资格门槛") or []
    invalid = gate.get("废标检查") or []
    lines.append(f"【门槛与废标】资格门槛 {len(qualify)} 条 · 废标检查 {len(invalid)} 条")
    lines.append("  资格门槛")
    if qualify:
        for row in qualify:
            lines.append(f"    {row.get('判定')} | {_cut(row.get('条件'))}{_page_text(row.get('页') or [])}")
    else:
        lines.append("    （无）")
    lines.append("  废标检查")
    if invalid:
        for row in invalid:
            lines.append(f"    {row.get('判定')} | {_cut(row.get('条件'))}{_page_text(row.get('页') or [])}")
    else:
        lines.append("    （无）")

    bundle = report.get("应交清单") or {}
    proofs = bundle.get("证明文件") or []
    forms = bundle.get("表单") or []
    lines.append(f"\n【应交清单】证明文件 {len(proofs)} 条 · 表单/函 {len(forms)} 条")
    lines.append("  证明文件")
    if proofs:
        for row in proofs:
            lines.append(f"    {row.get('判定')} | {_cut(row.get('名称'))}{_page_text(row.get('页') or [])}")
    else:
        lines.append("    （无）")
    lines.append("  表单/函")
    if forms:
        for row in forms:
            lines.append(
                f"    {row.get('判定')} | {_cut(row.get('名称'))} · {row.get('格式')}"
                f"{_page_text(row.get('页') or [])}"
            )
    else:
        lines.append("    （无）")

    times = report.get("关键时间") or []
    lines.append(f"\n【关键时间】{len(times)} 条")
    for row in times:
        lines.append(f"    {_cut(row.get('节点'), 24)}  {_cut(row.get('时间'), 40)}{_page_text(row.get('页') or [])}")
    if not times:
        lines.append("    （无）")

    sheets = report.get("评分表") or []
    if sheets:
        lines.append(f"\n【评分表】{len(sheets)} 张")
        for sheet in sheets:
            pages = sheet.get("页") or []
            lines.append("    第" + "、".join(str(page) for page in pages) + "页")
    scores = report.get("评分标准") or []
    lines.append(f"\n【评分标准】{len(scores)} 条")
    for row in scores:
        tail = f"  ← {row.get('预估')}" if row.get("预估") else ""
        lines.append(
            f"    {_cut(row.get('分项'), 28)}  {row.get('分值') or ''}{_page_text(row.get('页') or [])}{tail}"
        )
    if not scores:
        lines.append("    （无）")

    contracts = report.get("中标后合同") or []
    lines.append(f"\n【中标后合同】{len(contracts)} 条")
    for row in contracts:
        lines.append(f"    {_cut(row.get('项'), 16)}  {_cut(row.get('内容'), 56)}{_page_text(row.get('页') or [])}")
    if not contracts:
        lines.append("    （无）")

    matter = report.get("事项卡")
    if matter:
        lines.append(f"\n【事项卡】{matter.get('name') or '事项'}（多源覆盖 {matter.get('coverage') or ''}）")
        labels = (("amount", "金额"), ("method", "交纳方式"), ("verdict", "无效后果"), ("evidence", "凭证"))
        fields = matter.get("fields") or {}
        for key, label in labels:
            field = fields.get(key) or {}
            value = str(field.get("value") or "").replace("\n", " ")
            if len(value) > 68:
                value = value[:68] + "…"
            pages = sorted({
                ref.get("page") for ref in (field.get("refs") or []) if isinstance(ref, dict) and ref.get("page")
            })
            tail = "  [p" + ",".join(str(page) for page in pages) + "]" if pages else ""
            lines.append(f"    {label}：{value or '（待人工）'}{tail}")
    return "\n".join(lines)


def render_tables(result: dict) -> str:
    """打报告文本。评分表和事项卡若还没挂上，这里补一次。"""
    report = dict(result)
    if "评分表" not in report or "事项卡" not in report:
        attach_appendix(report, result.get("index"))
    return render_report(report)


def print_tables(result: dict) -> None:
    """把核对结果打到终端。"""
    print(render_tables(result))
