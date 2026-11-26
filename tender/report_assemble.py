"""把六表装配成对外报告。

抽取层仍是 feibiao / cailiao / kongwei / shijian / pingfen / hetong。
本模块只读这些行，装成「门槛与废标 + 应交清单 + 关键时间 + 评分标准 + 附录」。
字段名对齐 `docs/计划/输出形态重构-示范.yaml`。

公司对照的满足 / 不满足只允许出现在门槛与废标、以及应交清单里的证明文件。
表单/函按原文分档：必须交或实质性格式才是「要交」，条件对不上公司是「无须提供」，其余「人工看」。
"""

from __future__ import annotations

import re
from types import SimpleNamespace

from tender.tiers import kind_of

# 表单不对照公司有没有这份材料，所以不出现这两种结论。
_FORM_FORBIDDEN = ("满足", "不满足")
# 原文里出现这些，才把表单判成「要交」。
_FORM_MUST = ("实质性", "必须提供", "否则无效", "投标无效", "作无效")

# 投标阶段才留在「关键时间」。履约期、工期、质保归合同或丢掉。
_BID_TIME = ("截止", "开标", "有效期", "解密", "质疑", "获取", "递交", "投标", "公告", "澄清")
_PERF_TIME = ("履约期", "工期", "服务期", "质保", "缺陷责任", "验收后", "开工后", "竣工后")
_AFTER_AWARD = ("支付", "验收", "开工", "竣工")



def _rows(state: dict, key: str) -> list:
    """兼容流水线结果（顶层六键）和网页任务（tables 里六键）。"""
    tables = state.get("tables")
    if isinstance(tables, dict) and key in tables:
        return list(tables.get(key) or [])
    return list(state.get(key) or [])


def _pages(row: dict) -> list[int]:
    pages = []
    for ref in row.get("refs") or []:
        page = ref.get("page") if isinstance(ref, dict) else None
        if isinstance(page, int):
            pages.append(page)
    return sorted(set(pages))


def _sort_by_page(rows: list[dict]) -> list[dict]:
    """同一分组内按最小页码从小到大。没有页码的放最后，同页保持原顺序。"""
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
            row["页"] = _pages(row)
        ordered.append(row)
    return ordered


def _note(*parts: str) -> str:
    seen = []
    for part in parts:
        text = str(part or "").strip()
        if text and text not in seen:
            seen.append(text)
    return "；".join(seen)


def _kind(row: dict) -> str:
    """资格门槛 / 废标检查。已有 kind 优先，否则用 tiers.kind_of。"""
    kind = str(row.get("kind") or "").strip()
    if kind in ("资格门槛", "资格"):
        return "资格门槛"
    if kind in ("无效情形", "废标", "废标检查"):
        return "废标检查"
    refs = [SimpleNamespace(text=str((ref or {}).get("text") or "")) for ref in (row.get("refs") or [])]
    proxy = SimpleNamespace(
        condition=str(row.get("condition") or ""),
        note=str(row.get("note") or ""),
        refs=refs,
    )
    return "资格门槛" if kind_of(proxy) == "资格门槛" else "废标检查"


def _gate_row(row: dict, group: str) -> dict:
    return {
        "分组": group,
        "条件": str(row.get("condition") or "").strip(),
        "判定": str(row.get("verdict") or "人工看"),
        "页": _pages(row),
        "备注": _note(row.get("company"), row.get("note")),
        "档": str(row.get("tier") or ""),
        "星标": bool(row.get("star")),
        "refs": list(row.get("refs") or []),
    }


def is_performance_time(row: dict) -> bool:
    """明显的履约期、工期、中标后「N 日内」不进关键时间。"""
    name = str(row.get("name") or "")
    when = str(row.get("when") or "")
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


def _form_blob(row: dict) -> str:
    parts = [str(row.get("form") or ""), str(row.get("note") or "")]
    for ref in row.get("refs") or []:
        if isinstance(ref, dict):
            parts.append(str(ref.get("text") or ""))
    return "\n".join(parts)


def _form_verdict(row: dict, company: dict) -> str:
    """表单判定。条件对不上优先于「必须提供」，避免联合体协议被写成要交。"""
    name = str(row.get("form") or "")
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


def _form_rows(rows: list[dict], company: dict | None = None) -> list[dict]:
    """一行一张表。格式看 note 里有没有「实质性」，不再按格子合并。"""
    company = company or {}
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("form") or "").strip()
        if not name:
            continue
        note = str(row.get("note") or "").strip()
        forced = "实质性" in (name + note)
        if note.startswith("缺字段") or note in ("实质性格式", "实质性"):
            note = ""
        out.append({
            "类型": "表单/函",
            "名称": name,
            "格式": "格式强制" if forced else "普通格式",
            "判定": _form_verdict(row, company),
            "页": _pages(row),
            "备注": note,
            "refs": list(row.get("refs") or []),
        })
    return out


def _hetong_rows(rows: list[dict]) -> list[dict]:
    """合同行原样改名。收窄发生在抽取，这里不再丢掉。"""
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = str(row.get("item") or "").strip()
        content = str(row.get("content") or "").strip()
        if not item and not content:
            continue
        out.append({
            "项": item,
            "内容": content,
            "页": _pages(row),
            "备注": str(row.get("note") or "").strip(),
            "refs": list(row.get("refs") or []),
        })
    return out


def _matter(state: dict, extras: dict | None) -> dict | None:
    if extras is None and state.get("index") is not None:
        from tender.report_extras import collect
        extras = collect(state["index"])
    if not extras:
        return None
    matter = extras.get("matter")
    return matter or None


def assemble(state: dict, extras: dict | None = None) -> dict:
    """六表 → 新形态。`extras` 为 None 且带 index 时，顺带收集事项卡。"""
    qualify = []
    invalid = []
    for row in _rows(state, "feibiao"):
        if not isinstance(row, dict):
            continue
        group = _kind(row)
        item = _gate_row(row, group)
        if not item["条件"]:
            continue
        if group == "资格门槛":
            qualify.append(item)
        else:
            invalid.append(item)
    # #region agent log
    try:
        import json as _json
        import time as _time
        _q = [x["条件"][:40] for x in qualify if "无后果词" in (x.get("备注") or "")]
        _v = [x["条件"][:40] for x in invalid if "无后果词" in (x.get("备注") or "")]
        with open("/Users/ning/Desktop/tender-lint/.cursor/debug-e98fce.log", "a", encoding="utf-8") as _f:
            _f.write(_json.dumps({
                "sessionId": "e98fce",
                "hypothesisId": "C",
                "location": "report_assemble.py:assemble",
                "message": "无后果词行落进哪个分组",
                "data": {"资格门槛": len(_q), "废标检查": len(_v), "废标样例": _v[:8], "资格样例": _q[:4]},
                "timestamp": int(_time.time() * 1000),
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass
    # #endregion

    proofs = []
    for row in _rows(state, "cailiao"):
        if not isinstance(row, dict):
            continue
        name = str(row.get("material") or "").strip()
        if not name:
            continue
        proofs.append({
            "类型": "证明文件",
            "名称": name,
            "判定": str(row.get("verdict") or "人工看"),
            "页": _pages(row),
            "备注": _note(row.get("company"), row.get("note")),
            "refs": list(row.get("refs") or []),
        })

    times = []
    for row in _rows(state, "shijian"):
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        when = str(row.get("when") or "").strip()
        if not name and not when:
            continue
        times.append({
            "节点": name,
            "时间": when,
            "页": _pages(row),
            "备注": str(row.get("note") or "").strip(),
            "refs": list(row.get("refs") or []),
        })

    sheets = []
    index = state.get("index")
    for table in getattr(index, "tables", None) or []:
        if getattr(table, "kind", "") != "pingfen" or not getattr(table, "rows", None):
            continue
        sheets.append({
            "id": table.id,
            "页": list(table.pages or []),
            "html": table.to_html(),
        })

    scores = []
    for row in _rows(state, "pingfen"):
        if not isinstance(row, dict):
            continue
        item = str(row.get("item") or "").strip()
        if not item:
            continue
        estimate = str(row.get("estimate") or "").strip()
        if str(row.get("nature") or "") == "主观":
            estimate = "主观分，不预估"
        scores.append({
            "分项": item,
            "分值": str(row.get("score") or "").strip(),
            "标准": str(row.get("standard") or "").strip(),
            "预估": estimate,
            "性质": str(row.get("nature") or "").strip(),
            "页": _pages(row),
            "备注": _note(row.get("company"), row.get("note")),
            "refs": list(row.get("refs") or []),
        })

    report = {
        "门槛与废标": {
            "资格门槛": _sort_by_page(qualify),
            "废标检查": _sort_by_page(invalid),
        },
        "应交清单": {
            "证明文件": _sort_by_page(proofs),
            "表单": _sort_by_page(_form_rows(_rows(state, "kongwei"), state.get("company") or {})),
        },
        "关键时间": _sort_by_page(times),
        "评分标准": _sort_by_page(scores),
        "评分表": sheets,
        "中标后合同": _sort_by_page(_hetong_rows(_rows(state, "hetong"))),
        "事项卡": _matter(state, extras),
    }
    check_company_scope(report)
    return report


def check_company_scope(report: dict) -> None:
    """表单/函不得出现满足或不满足。"""
    bad = []
    for row in (report.get("应交清单") or {}).get("表单") or []:
        verdict = str(row.get("判定") or "")
        if verdict in _FORM_FORBIDDEN:
            bad.append(str(row.get("名称") or ""))
    if bad:
        raise AssertionError("表单不得对照 company：" + "、".join(bad))


def _page_text(pages: list) -> str:
    if not pages:
        return ""
    return "  [p" + ",".join(str(page) for page in pages) + "]"


def _cut(text: str, limit: int = 64) -> str:
    text = str(text or "").replace("\n", " ").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def render_report(report: dict) -> str:
    """新形态纯文本。旧六表文本仍由 workflow 在 TENDER_REPORT=legacy 时输出。"""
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
