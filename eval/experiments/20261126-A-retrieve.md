# 20261126-A

- 方案 ID: A
- flag: `TENDER_FEIBIAO=retrieve`
- commit: `7e86ce7`（工作区含未提交的 B1 改动；本跑强制 retrieve）
- 引擎: v2 · repeats: 1 · workers: 1
- 命令: `TENDER_FEIBIAO=retrieve … eval/run_regression.py --engine v2 --repeats 1 --workers 1`
- 原始: `data/regression/20261126-021626/` · `eval/experiments/_raw-A-*.json`

## 数字

| 项 | 值 |
|---|---|
| 门禁正例 | **13/18**（稳定同） |
| 负例 | **3/3** · 违规 0 |
| flaky | 0 |
| ★ 覆盖标记页 | 2 |
| 耗时 | 61.7s |

分文档正例：北京 7/8 · 崇左 3/5 · 温岭 3/5

废标输出覆盖率（`coverage.py` / MUST_FAIL 分母）：

| 文档 | 候选 | 覆盖率 | 表行 |
|---|---|---|---|
| beijing_road | 22 | **50%** | 19 |
| chongzuo_green | 47 | **6%** | 13 |
| wenling_video | 14 | **50%** | 16 |

## 结论

- 对照基线用；负例干净。
- 崇左覆盖极低（检索失效），与实验文档一致。
