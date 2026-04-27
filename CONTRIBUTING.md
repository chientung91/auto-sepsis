# 贡献指南（Contributing）

欢迎贡献：新增研究 stage、完善本地数据适配、增强质量门禁、改进 Web 交互、补充文档与示例。

> 注意：请勿在 PR 中提交任何真实医疗数据（例如 `final_data/`、`artifacts/`、截图、含患者姓名的日志等）。

## 本地开发

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -U pip
python -m pip install -e .
```

## 运行基础冒烟检查

```bash
. .venv/bin/activate
python -m compileall -q src
python -c "import icu_autoresearch; print('import ok')"
```

## 新增一个研究 Stage（推荐流程）

1) 在 `src/icu_autoresearch/stages.py` 新增一个 `Stage` 子类：
- `stage_id`：稳定、不变（例如 `40_xxx`）
- `title`：给人看的标题
- `should_run(ctx)`：可选（按 topic/plan 决定是否运行）
- `run(ctx)`：写入产物、返回 `StageResult(artifacts=...)`

2) 在 `default_stages()` 注册执行顺序。

3) 产物规范建议：
- 写入 `stages/<stage_id>/_DONE.json` 由 Runner 自动完成
- 你的 stage 自己在 `stages/<stage_id>/` 下输出结构化文件（json/csv/png/pdf）
- 如果 stage 可参数化：读取 `stages/<stage_id>/guide.yaml`，并写出 `effective_config.json`

## 新增/扩展 guidance schema（让 Web 自动渲染表单）

在 `src/icu_autoresearch/guidance_schema.py` 的 `schemas()` 增加对应 stage 的 schema：
- `stage_id`
- `root_key`（写入 `guide.yaml` 的顶层键）
- `fields`（字段名/类型/占位/说明）

Web 会自动把 schema 渲染成表单并写入 `guide.yaml`。

## 质量门禁（Quality Gate）

质量门禁 stage：`90_quality_gate`，逻辑见：
- `src/icu_autoresearch/quality_gate.py`

请优先新增 **warning** 级检查（不阻断运行），必要时再引入 strict 模式。

