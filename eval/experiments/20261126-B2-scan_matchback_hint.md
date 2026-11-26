# 20261126-B2

- 方案 ID: B2
- flag: `TENDER_FEIBIAO=scan_matchback_hint`
- commit: 同 B1 工作区（全扫+回链+任务提示）
- 引擎: v2 · repeats: 1 · workers: 1
- 命令: `TENDER_FEIBIAO=scan_matchback_hint … eval/run_regression.py --engine v2 --repeats 1 --workers 1`
- 原始: `data/regression/20261126-022252/` · `eval/experiments/_raw-B2-*.json`

## 数字

| 项 | B2 | vs A | vs B1 |
|---|---|---|---|
| 门禁正例 | **10/18** | −3 | **+2** |
| 负例 | **3/3** · 违规 0 | 持平 | 持平 |
| ★ 覆盖标记页 | 4 | +2 | −1 |
| 耗时 | 106.2s | +44s | +18s |

分文档正例：北京 4/8 · 崇左 3/5 · 温岭 3/5

废标输出覆盖率（与 B1 同档）：北京 36% · 崇左 32% · 温岭 21%

## 题级对照

A hit → B2 仍未中：`bj-cap`、`bj-director`、`bj-validity`、`cz-bond`

相对 B1 找回：`bj-qualification`、`cz-cap`（后者 A 也未中）

无 B1 有而 B2 丢掉的题。

## 结论

- 任务提示有用（8→10），**仍明显低于 A（13）**。
- `bj-cap` / `bj-validity` 等仍 absent/miss——提示词未足够拉动限价/有效期。
- **不升基线**；默认可继续 B1 或改回 A 作交付默认。
- 若继续挖全扫：加强提示（点名页/措辞）或 hybrid（检索 hits 并进首包）；否则实验线冻结，生产默认改回 `retrieve`。
