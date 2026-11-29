# 招标文件体检 · tender-lint

像 lint 检查代码那样检查招标文件：不生成标书，只挑出会废标、会丢分、会缺材料的条款，每条标到页码。

投标人下载招标文件之后、动手写投标文件之前，用它把这份文件读一遍：列出门槛与废标、应交清单（证明文件 / 表单）、关键时间、评分标准、中标后合同，每条带页码；再拿 `company.yaml` 去对，标出缺什么。

不生成整本标书，不判断能不能中标。演示用政府采购网公开文件和虚构公司，不是真投标。

## 它解决什么

招标文件一百多页，「保证金」「资格」「业绩」在须知、评分、合同里都会出现。整份一起搜，容易把履约保证金当成投标保证金。本项目先切章，再只在该章里检索。

默认是四段固定流水线（解析 → 抽取 → 比对 → 校验），不是聊天 Agent。模型主要做抽字段和对照 YAML；没有页码就标「人工看」，不猜。旁路可提问（`ask`），最多几步工具调用。

## 怎么跑

环境：conda 环境 `report-rag`（Python 3.12）。

```bash
conda activate report-rag
pip install -r requirements.txt
```

下载三份公开招标 PDF（体积较大，不进 Git）：

```bash
# 命令见 sample/sources.md
```

核对（默认引擎 v2）：

```bash
python main.py check sample/beijing_road.pdf sample/beijing_road_company.yaml
```

提问（只在指定章节里搜）：

```bash
python main.py ask "投标保证金多少？" --pdf sample/beijing_road.pdf
python main.py ask "价格分：基准价 42 万，报价 45 万，满分 30" --pdf sample/beijing_road.pdf
```

界面（Starlette + `static/index.html`）：

```bash
python main.py web
# 浏览器打开 http://127.0.0.1:8765
```

左侧是门槛与废标、应交清单、时间、评分；合同和事项卡在附录。点一行，右侧用原件页图按块坐标画框。可切换「解析文本」。没有页码的行不画框。

## 目录

```
main.py              CLI：parse / sections / index / check / ask / web
tender/              核对主路径
  parse.py           按页抽文本和 bbox，渲页图
  sections.py        切章、用别名标类型
  index.py           按章建 BM25 + FAISS
  tables.py          行模型（门槛 / 证明 / 表单 / 时间 / 评分 / 合同）
  workflow.py        各块抽取与出表（v1 五节点；也被 v2 复用）
  workflow_v2.py     四段流水线入口（默认）
  engine.py          v1 / v2 开关（默认 v2）
  stages/            解析 / 抽取 / 比对 / 校验
  contracts.py       段间契约模型
  tools.py           search_section / follow_reference / read_company / calc_price_score
  ask_box.py         提问框，最多 5 步工具循环
  web.py             HTTP 服务，托管 static/
  llm.py             对话模型客户端
sample/              三份招标 PDF，各配一份同名公司 yaml
static/              核对页面（index.html + PDF.js）
docs/                规则 / 计划 / 归档（计划里过时稿开头有标注）
ontology/            本体 TTL + terms.yaml（检索同义）+ 自检脚本
eval/                题集、门禁、专项、演示、快照
data/                运行时索引和上传缓存（不进 Git）
```

`app.py` 是旧的 Streamlit 界面，日常不用；主界面走 `main.py web`。

## 不做

扫描件 OCR、Word 招标文件、工程量清单、围串标、资质在线验真、自动写技术方案正文。

旧的报销制度影响面对照不在本分支。完整代码在 tag `v-impact-baseline` 和分支 `feat/policy-impact`。

## 三种表示，各管一段

同一份招标文件，项目里有三种「知识」的表示，分工不重叠：

| 表示 | 存在哪 | 回答什么问题 | 失败长什么样 |
|---|---|---|---|
| 报告块 | `tender/tables.py` + `workflow` 出表 | 这一条是什么、判成满足还是人工看 | 抽漏一行、页码标错 |
| 向量检索 | `tender/index.py`（按章 BM25 + FAISS） | 这句话在招标文件的哪一段 | 把履约保证金当投标保证金 |
| 本体 | `ontology/tender.ttl` | 这条判定该挂哪些证据、缺什么就不许下结论 | 判定没有 `hasEvidence` |

三者不是三套系统：检索负责找原文，表格是输出格式，本体是**约束**——它管的是「一条结论必须带得出页码」，而不是「能不能答对」。运行时检索同义还读 `ontology/terms.yaml`。

和常见的 GraphRAG 也不一样：本项目不建实体消歧、不做社区摘要、不跑多跳推理。图谱只有二十来个类，作用是让「判定—证据—页码」这条链有固定落点。

## 评测

目录索引见 [`eval/README.md`](eval/README.md)。

- `eval/questions.json`：整包兼容题集（21 条：18 正 + 3 负）
- `eval/questions_feibiao_L0.json` / `L1.json`：废标原料 / 对照分层尺
- `eval/compare.py`：对一次 check 的文本输出打分，不调模型

```bash
python eval/compare.py data/step_output/beijing_road/04_check.txt --doc beijing_road -v
# 改行为后的硬门禁
python eval/run_regression.py --engine v2
```

它报三个数：抽到了没（absent）、出处对不对（miss）、全对（hit）。
