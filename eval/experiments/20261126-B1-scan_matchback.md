# 20261126-B1

- 方案 ID: B1
- flag: `TENDER_FEIBIAO=scan_matchback`（生产默认）
- commit: `7e86ce7` + 未提交的阶段 0→1（match_back / 实验树）
- 引擎: v2 · repeats: 1 · workers: 1
- 命令: `TENDER_FEIBIAO=scan_matchback … eval/run_regression.py --engine v2 --repeats 1 --workers 1`
- 原始: `data/regression/20261126-021737/` · `eval/experiments/_raw-B1-*.json`

## 数字

| 项 | 值 | 相对 A |
|---|---|---|
| 门禁正例 | **8/18** | **−5** |
| 负例 | **3/3** · 违规 0 | 持平 |
| flaky | 0 | 持平 |
| ★ 覆盖标记页 | **5** | **+3** |
| 耗时 | 88.4s | +27s |

分文档正例：北京 3/8 · 崇左 2/5 · 温岭 3/5

全扫包数（日志）：北京 5 · 崇左 8 · 温岭 5；无后果词标记：北京 4 / 崇左 19 / 温岭 8

废标输出覆盖率：

| 文档 | 候选 | 覆盖率 | 表行 | vs A |
|---|---|---|---|---|
| beijing_road | 22 | **36%** | 13 | −14pp |
| chongzuo_green | 47 | **32%** | 30 | **+25pp** |
| wenling_video | 14 | **21%** | 20 | −29pp |

## A→B1 掉的正例

| 题 | A | B1 |
|---|---|---|
| bj-cap | hit | absent |
| bj-director | hit | miss |
| bj-qualification | hit | absent |
| bj-validity | hit | miss |
| cz-bond | hit | miss |

无 B1 独得题。

## 相对 A

- 正例明显变差（丢限价/有效期/资质等，符合「全扫丢了 query 任务提示」）
- ★ 页覆盖更好
- 崇左覆盖率大涨；北京/温岭覆盖率反而掉（回链失败清空 refs、或漏抽）
- 负例未恶化

## 结论

- **暂不升基线、不把 B1 当「就要这条线」的收口。**
- 代码默认可维持 B1 继续实验；对照/交付仍建议 `TENDER_FEIBIAO=retrieve`。
- 下一步优先 **B2**（`scan_matchback_hint`：限价/有效期/解密等任务提示），再双跑。
