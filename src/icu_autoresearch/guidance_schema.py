from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Optional


FieldType = Literal["str", "float", "int", "bool", "int_list", "str_list"]


@dataclass(frozen=True)
class GuidanceField:
    name: str
    field_type: FieldType
    label: str
    help: str = ""
    placeholder: str = ""
    required: bool = False


@dataclass(frozen=True)
class StageGuidanceSchema:
    stage_id: str
    root_key: str  # e.g. sepsis_misdx / bundle_timing / bundle_v3
    title: str
    fields: List[GuidanceField]


def schemas() -> Dict[str, StageGuidanceSchema]:
    """
    结构化 guidance 的“渲染 schema”（用于 Web 表单）。
    约定：提交后会写入 stages/<stage_id>/guide.yaml，结构为：
      {root_key: {field: value, ...}}
    """
    return {
        "10_sepsis_misdx": StageGuidanceSchema(
            stage_id="10_sepsis_misdx",
            root_key="sepsis_misdx",
            title="脓毒症漏诊/误诊：规则阈值与关键词",
            fields=[
                GuidanceField(
                    name="lactate_threshold",
                    field_type="float",
                    label="乳酸阈值",
                    help="规则参考标准：乳酸 >= 阈值",
                    placeholder="e.g. 2.0",
                ),
                GuidanceField(
                    name="map_threshold",
                    field_type="float",
                    label="MAP 阈值",
                    help="规则参考标准：MAP < 阈值",
                    placeholder="e.g. 65",
                ),
                GuidanceField(
                    name="feature_window_hours",
                    field_type="int",
                    label="特征窗口（小时）",
                    help="入 ICU 后用于抽取乳酸/MAP等特征的时间窗",
                    placeholder="e.g. 24",
                ),
                GuidanceField(
                    name="diagnosis_window_hours",
                    field_type="int",
                    label="诊断窗口（小时）",
                    help="入 ICU 后用于检索诊断文本的时间窗",
                    placeholder="e.g. 48",
                ),
                GuidanceField(
                    name="abx_terms",
                    field_type="str_list",
                    label="抗菌药关键词（逗号分隔）",
                    help="用于判定疑似感染（ORDER_TEXT 命中任一关键词）",
                    placeholder="头孢,美罗培南,万古霉素,...",
                ),
                GuidanceField(
                    name="culture_terms",
                    field_type="str_list",
                    label="培养关键词（逗号分隔）",
                    help="用于判定疑似感染（ORDER_TEXT 命中任一关键词）",
                    placeholder="血培养,痰培养,尿培养,...",
                ),
                GuidanceField(
                    name="sepsis_terms",
                    field_type="str_list",
                    label="脓毒症诊断关键词（逗号分隔）",
                    help="用于判定文本诊断（diagnose/emr/nursing 命中任一关键词）",
                    placeholder="脓毒,败血,sepsis,感染性休克,...",
                ),
            ],
        ),
        "20_bundle_timing_v1v2": StageGuidanceSchema(
            stage_id="20_bundle_timing_v1v2",
            root_key="bundle_timing",
            title="6h bundle 时序：网格与关键词",
            fields=[
                GuidanceField(
                    name="tf_grid",
                    field_type="int_list",
                    label="补液阈值网格 tf（小时）",
                    help="逗号分隔整数，例如 1,2,3,4,6",
                    placeholder="1,2,3,4,6",
                ),
                GuidanceField(
                    name="tv_grid",
                    field_type="int_list",
                    label="升压阈值网格 tv（小时）",
                    help="逗号分隔整数，例如 1,2,3,4,6,12,24",
                    placeholder="1,2,3,4,6,12,24",
                ),
                GuidanceField(
                    name="feature_window_hours",
                    field_type="int",
                    label="特征窗口（小时）",
                    help="用于抽取 6h 内指标（默认 6）",
                    placeholder="6",
                ),
                GuidanceField(
                    name="dx_window_hours",
                    field_type="int",
                    label="诊断窗口（小时）",
                    help="用于判断 diagnosed_text 的时间窗（默认 48）",
                    placeholder="48",
                ),
                GuidanceField(
                    name="bootstrap_n",
                    field_type="int",
                    label="v2 IPTW bootstrap 次数",
                    help="用于 RD 的 bootstrap CI（默认 200）",
                    placeholder="200",
                ),
                GuidanceField(
                    name="crystalloid_terms",
                    field_type="str_list",
                    label="晶体液关键词（逗号分隔）",
                    help="定义补液启动（crystalloid_only）",
                    placeholder="0.9%氯化钠,林格,乳酸林格,...",
                ),
                GuidanceField(
                    name="albumin_terms",
                    field_type="str_list",
                    label="白蛋白关键词（逗号分隔）",
                    help="补液定义敏感性：crystalloid_plus_albumin",
                    placeholder="白蛋白",
                ),
                GuidanceField(
                    name="vaso_terms",
                    field_type="str_list",
                    label="升压药关键词（逗号分隔）",
                    help="定义升压药启动时间",
                    placeholder="去甲肾上腺素,肾上腺素,多巴酚丁胺,...",
                ),
            ],
        ),
        "30_bundle_target_trial_v3": StageGuidanceSchema(
            stage_id="30_bundle_target_trial_v3",
            root_key="bundle_v3",
            title="目标试验 v3：网格与最小样本门槛",
            fields=[
                GuidanceField(
                    name="tv_grid",
                    field_type="int_list",
                    label="升压阈值网格 tv（小时）",
                    help="逗号分隔整数，例如 6,12,24",
                    placeholder="6,12,24",
                ),
                GuidanceField(
                    name="min_meet",
                    field_type="int",
                    label="最小 meet 样本数",
                    help="每个 regime 下 meet 人数少于该值则不输出结果",
                    placeholder="10",
                ),
                GuidanceField(
                    name="search_window_hours",
                    field_type="int",
                    label="识别时间搜索窗（小时）",
                    help="从 IN_TIME 起向后搜索 infection/shock 时间的最大范围",
                    placeholder="48",
                ),
                GuidanceField(
                    name="horizon_hours",
                    field_type="int",
                    label="horizon（小时）",
                    help="index_time 后要求满足策略的窗口（对标 bundle 6h）",
                    placeholder="6",
                ),
                GuidanceField(
                    name="require_diagnose_record",
                    field_type="bool",
                    label="仅有诊断记录人群",
                    help="true=主口径 230；false=全入科口径 284（若可用）",
                    placeholder="true/false",
                ),
                GuidanceField(
                    name="bootstrap_n",
                    field_type="int",
                    label="bootstrap 次数",
                    help="（预留）用于不确定性估计的重采样次数",
                    placeholder="200",
                ),
                GuidanceField(
                    name="seed",
                    field_type="int",
                    label="随机种子",
                    help="影响 bootstrap/抽样等随机过程",
                    placeholder="42",
                ),
            ],
        ),
    }

