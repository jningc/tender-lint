# 20261126 掉点根因（A vs B1/B2）

## 结论先说

**不是「校验阶段把对的行删掉了」。**
无后果词只写 note；B1/B2 空页码行约 0。掉分主因是 **MapReduce 漏抽 / 抽错**，外加几处为检索时代写的逻辑在全扫下别扭。

## 证据

| 题 | A | B1 | B2 |
|---|---|---|---|
| bj-cap | hit | absent（0 行） | absent |
| bj-validity | hit | absent | absent |
| cz-bond | hit（不收取） | absent | absent |
| bj-director | hit p4 不满足 | miss p41 满足（错条款） | 同 B1 |
| bj-qualification | hit | absent | hit（note 曾带无后果词） |

## 校验项去留

| 项 | 门禁影响 | 处置 |
|---|---|---|
| 无后果词只标 note | 几乎无 | 改：看 refs 全文，不只 condition |
| match_back 失败清空 refs | 几乎无（B2 仅 1 行） | 改：失败保留模型 refs |
| 全扫不做 `_follow` | 页集合偏窄 | 改：扫完也 follow |
| 「抽 0 也对」+ 未强调限价/不收取 | 有（absent） | 改提示词 |
| `_stamp_pages` / tables 空行 | 仍合理 | 保留 |
| 格式章不扫 | 负例需要 | 保留 |

## 代码

见同日 `tender/workflow.py` 修改；重跑建议 `TENDER_FEIBIAO=scan_matchback_hint`。
