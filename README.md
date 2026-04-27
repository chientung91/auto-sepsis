# ICU 本地数据自动科研框架（auto-sepsis）

**目标**：面向“本地重症/ICU 多表结构化数据”，提供一个可复现、可审计、可交互的自动科研框架：从研究定义（cohort/时间零点/暴露/结局/分析方案）到运行管理（stages/HITL 门禁/断点续跑）、结果产物（表格/JSON/报告草稿/audit 证据链）。

本项目吸收两类核心理念：

- **ARIS（Auto-claude-code-research-in-sleep）**：工作流技能化、审计链、可复现产物
- **AutoResearchClaw**：多阶段 pipeline、HITL 模式（full-auto/gate-only/checkpoint/step-by-step/co-pilot/custom）、质量门禁

并对本地医疗数据做了强化：

- **数据适配优先**：用显式配置/画像避免“猜字段”
- **隐私最小暴露**：默认不输出直接标识符
- **证据链强绑定**：报告数字必须可追溯到产物文件（`audit.json`）

## 快速开始

> ⚠️ `final_data/` 为本地敏感数据目录，**不要上传到 GitHub**（已在 `.gitignore` 忽略）。

在项目根目录运行（macOS / zsh）：

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -U pip
python -m pip install -e .

# 1) 扫描本地数据，生成字段字典/主键/时间字段推断
icu-research data profile --data-dir final_data --out artifacts/data_profile

# 2) 校验研究定义（study_spec DSL，推荐先从示例开始改）
icu-research spec validate --spec configs/study_spec.example.yaml --base-dir .

# 2) 生成一个“研究运行目录”（可复现：配置快照 + 数据指纹 + 随机种子）
icu-research run init --topic "ICU 脓毒症漏诊与误诊率评估" --data-dir final_data --out artifacts/runs

# 3) 执行（Stage Pipeline：可断点续跑 + 审计 + 质量门禁）
icu-research run execute --run-dir artifacts/runs/<run_id>

# 4) 启动本地 Web（更适合日常交互）
icu-research web --host 127.0.0.1 --port 8000
```

## 你会得到什么（输出物）

每次运行输出到 `artifacts/runs/<run_id>/`：

- `manifest.json`：可复现清单（数据指纹、pipeline stage 状态、产物索引）
- `stages/<stage_id>/`：每阶段产物、`_DONE.json`、（可选）`guide.yaml`、`effective_config.json`
- `reports/paper_draft.md`：报告/论文草稿（由各 stage 回填）
- `reports/audit.json`：数字到证据文件的映射（反幻觉/反“凭空结果”）

## 运行方式一：CLI（可复现、可批量、适合跑大实验）

常用命令：

- **创建 run**：

```bash
icu-research run init --topic "..." --data-dir final_data --out artifacts/runs --mode full-auto
```

- **执行/断点续跑**：

```bash
icu-research run execute --run-dir artifacts/runs/<run_id>
```

- **查看暂停/阶段状态**：

```bash
icu-research run status --run-dir artifacts/runs/<run_id>
```

- **审批/驳回（HITL）**：

```bash
icu-research run approve --run-dir artifacts/runs/<run_id> --stage-id 20_bundle_timing_v1v2 --when post
icu-research run reject  --run-dir artifacts/runs/<run_id> --stage-id 20_bundle_timing_v1v2 --when post --reason "缺少关键基线"
```

## 运行方式二：本地 Web（交互更友好）

启动后访问 `http://127.0.0.1:8000`：

- 编辑/校验 `study_spec.yaml`
- 创建 run 时选择 HITL 模式（full-auto/gate-only/…）
- run 页面可：
  - 配置 per-stage policy
  - 注入 guidance（text/yaml/json 或 schema 表单）
  - 查看 stage 进度、产物路径、audit、effective config

## Pipeline：Stage 化执行（支持断点续跑）

框架内部使用 **Stage Pipeline** 执行研究。每个 run 会在：

- `stages/<stage_id>/` 下保存该阶段的产物与 `_DONE.json`（完成标记）
- `manifest.json` 的 `pipeline.stage_status` 记录阶段状态与产物路径

这带来几个关键好处：

- **断点续跑**：同一个 run 再次执行会自动跳过已完成阶段
- **可审计**：每个阶段都有独立产物目录，便于追溯
- **可扩展**：新增课题只需新增一个 Stage 并注册进默认 pipeline

当前内置阶段定义在 `src/icu_autoresearch/stages.py`，核心 Runner 在 `src/icu_autoresearch/pipeline.py`。

## HITL 模式（参考 AutoResearchClaw）

创建 run 时可指定 `--mode`：

- **full-auto**：全自动
- **gate-only**：仅在 `gate_stages` 指定阶段停下等待审批
- **checkpoint**：每个 stage 后都停下
- **step-by-step**：每个 stage 前后都停下
- **co-pilot**：轻量协作（允许 guidance 注入 + 指定阶段审批）
- **custom**：按 stage 自定义 pre/post 审批开关（见下）

## ResearchPlan（显式选择要跑哪些 stages）

每个 run 会生成一个 `research_plan.yaml` 模板。你可以填写要运行的 stage 列表，实现“同一 run 只跑某些阶段”：

```yaml
stages:
  - 00_bootstrap_report
  - 20_bundle_timing_v1v2
  - 90_quality_gate
params: {}
```

## Guidance（结构化参数化：让方案真的生效）

每个 stage 支持 `guide.yaml/guide.json/guide.txt`。推荐用 `guide.yaml`：

- `10_sepsis_misdx` 使用 root_key：`sepsis_misdx`
- `20_bundle_timing_v1v2` 使用 root_key：`bundle_timing`
- `30_bundle_target_trial_v3` 使用 root_key：`bundle_v3`

执行时每个 stage 会写：

- `guidance.used.json`：本次实际读取的结构化 guidance（留痕）
- `effective_config.json`：默认值 + overrides 合并后的最终生效配置（零确认成本）

## Quality Gate（质量门禁）

内置 `90_quality_gate`：

- 校验 `audit.json` 的证据链（source/key 可定位）
- 校验 guidance 覆盖项是否进入 effective config（防“写了但没生效”）

## 如何新增一个研究 Stage（开发者指南，简版）

1) 在 `src/icu_autoresearch/stages.py` 新增一个 `Stage` 子类，定义：
- `stage_id`（稳定、不变）
- `title`
- `should_run(ctx)`（可选，决定何时运行）
- `run(ctx)`：写入产物并返回 `StageResult(artifacts=...)`

2) 把它加入 `default_stages()` 的列表中（决定执行顺序）。

3) 在 `run execute` 或 Web 里创建新 run，执行即可在 `manifest.json` 看到该 stage 状态。

## 核心设计（针对本地 ICU 数据）

- **数据目录（Data Catalog）**：把每张表的主键、时间字段、事件语义写成结构化配置，避免“LLM 猜字段”。
- **统一事件模型（Event Log）**：将医嘱/检验/生命体征/护理/病历按 `INWARD_VISIT_ID` + 时间轴对齐，形成可重复使用的研究底座。
- **可复现与审计**：每次研究运行都输出 `manifest.json`（数据指纹、代码版本、参数、随机种子、产物路径）与 `audit.json`（禁止凭空数字）。
- **HITL 门禁**：在“队列入组/终点定义/混杂控制/结论措辞”处设置人工检查点（默认先做轻量版）。

## 目录结构

```
auto-sepsis/
  final_data/                    # 你的本地数据（不改动、不上传）
  src/icu_autoresearch/          # 框架代码（CLI + 数据适配 + 研究管线）
  configs/                       # 配置样例
  artifacts/                     # 输出（数据字典、run、报告、图表、审计）
```

## 重要提示（隐私与合规）

`final_data/` 中包含姓名等敏感信息（例如 `PATIENT_NAME`）。本框架默认：

- 不在报告中输出任何直接标识符
- 运行日志会对疑似姓名字段做脱敏（可配置）
- 输出中只保留聚合统计与模型参数（不导出原始文本）

## 发布到 GitHub 的建议

- 仅提交代码与配置样例，不提交：
  - `final_data/`（敏感数据）
  - `artifacts/`（运行产物）
  - `.venv/`（本地环境）

你可以在 README 中引导用户把自己的数据放到 `final_data/`，再按上述流程运行。

## License

MIT（见 `LICENSE`）。

## Contributing

见 `CONTRIBUTING.md`。

## Responsible Use

见 `RESPONSIBLE_USE.md`（医疗数据与自动写作的使用边界与建议）。

