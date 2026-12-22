"""Metric semantics only. Numeric gates belong to references/metrics.md and V2 calculators."""
from __future__ import annotations


def _metric(label, unit, source, missing, comparable):
    return dict(label=label, unit=unit, source=source, missing=missing, comparable=comparable)


METRICS = {
    'run_days': _metric('已记录跑步天数', '天', 'activities', '缺失不判缺勤', '同一窗口按本地日去重'),
    'weighted_pace_sec_km': _metric('实测加权配速', 's/km', 'activities', '缺少完整同口径计时与距离', '同计时口径总时长除以对应总距离'),
    'completion_rate': _metric('计划执行率', 'ratio', 'reconcile', '未核实的训练不计分母', '只统计已确认且有计划的课次'),
    'interval_work_sec_km': _metric('间歇工作段配速变化', 's/km', 'activities', '不能用全课均速替代', '组距、恢复和场地相似'),
    'threshold_work_sec_km': _metric('阈值工作段配速变化', 's/km', 'activities', '不能用全课均速替代', '同源、同目的、相似时长'),
    'sleep': _metric('主睡眠时长', 'h', 'sleep', '无时长不以评分代替', '同设备、同主睡眠口径'),
    'hrv': _metric('睡眠 HRV', 'ms', 'sleep_hrv', '缺测不推断恢复差', '同设备夜间读数与个人基线'),
    'resting_hr': _metric('静息心率', 'bpm', 'resting_hr', '不足时不判断偏移', '与排除最新值的个人中位数比较'),
    'stress': _metric('压力均值', 'score', 'stress', '未佩戴不算低压力', '同一厂商算法'),
    'recovery': _metric('恢复度', '%', 'recovery', '缺测不作低恢复', '仅 COROS 恢复百分比'),
    'training_readiness': _metric('训练准备度', 'score', 'garmin_training_readiness', '无值不换算恢复度', '仅 Garmin 同量表'),
    'body_battery': _metric('身体电量', 'score', 'garmin_body_battery', '无值不换算恢复度', '仅 Garmin 同量表'),
    'load_ratio': _metric('急慢性负荷比', 'ratio', 'training_load', '改查活动趋势与体感', '同来源且推导方式相同'),
    'run_km': _metric('近期已记录跑量', 'km', 'activities', '缺测不等于零跑量', '同窗口、同来源、距离完整'),
    'quality_count': _metric('近期已识别质量课', '次', 'activities', '未知强度不作轻松课', '同窗口、同强度分类'),
    'aerobic_pace_sec_km': _metric('相近心率下有氧配速变化', 's/km', 'activities', '样本不足不报变化', '同源、非越野、非质量课；天气路线仍有影响'),
    'long_drift_bpm': _metric('长距离心率漂移变化', 'bpm', 'activities', '无分段不估计漂移', '同来源、相似地形与配速'),
    'pain_score': _metric('自述疼痛', 'score', 'subjective', '未报告不等于无痛', '同一人的相同量表'),
    'fatigue_score': _metric('自述疲劳', 'score', 'subjective', '未报告不推断疲劳', '同一人的相同量表'),
    'break_days': _metric('自述停训天数', '天', 'subjective', '记录空档不等于停训', '仅采用本人确认的停训'),
    'race_time': _metric('同距离实测用时中位数', 's', 'activities', '缺少可比比赛时只做目标试算', '同距离比赛或计时测试的经过时间'),
}


def _question(prompt, metrics, boundary):
    return {'prompt': prompt, 'metrics': metrics.split(), 'boundaries': [boundary]}


QUESTIONS = {
    'performance': _question('最近跑得更快了吗？', 'weighted_pace_sec_km aerobic_pace_sec_km threshold_work_sec_km interval_work_sec_km long_drift_bpm', '训练结构改变也会改变均速，不能用均速替代比赛成绩。'),
    'interval': _question('间歇训练有用吗？', 'interval_work_sec_km threshold_work_sec_km recovery', '工作段变快不能单独证明训练有效。'),
    'endurance': _question('长跑为什么后程掉速？', 'long_drift_bpm aerobic_pace_sec_km run_km', '先核对赛道、停表和补给，不能单凭漂移归因。'),
    'readiness': _question('今天能否照计划训练？', 'sleep hrv resting_hr stress recovery load_ratio run_km pain_score fatigue_score', '灯色不是加量许可；实际课程仍须通过当日处方校验。'),
    'recovery': _question('恢复如何？', 'sleep hrv resting_hr stress recovery fatigue_score pain_score', '不同厂商的恢复量表不能互换，也不能用于医学诊断。'),
    'load': _question('近期负荷是否合适？', 'load_ratio run_km quality_count fatigue_score', '活动负荷推导不是手表实测；漏同步不能按休息处理。'),
    'progression': _question('可以推进下一阶段吗？', 'break_days run_km quality_count load_ratio aerobic_pace_sec_km long_drift_bpm pain_score', '计划阶段不代表已适应，进阶要结合实际完成和恢复复核。'),
    'aerobic': _question('有氧能力有变化吗？', 'aerobic_pace_sec_km long_drift_bpm run_km', '配速和漂移是观测，不排除环境、坡度和补给差异。'),
    'goal': _question('目标与实测表现的差距？', 'race_time run_km long_drift_bpm', '个人实测范围不是比赛预测概率，目标时间不是能力证据。'),
    'pain': _question('有疼痛还能训练吗？', 'pain_score fatigue_score break_days', '不能诊断伤病，出现警讯须停止训练并寻求专业评估。'),
    'adherence': _question('训练是否按计划完成？', 'run_days run_km completion_rate quality_count break_days', '只看活动不能判定漏课；用 review 核对日期和强度。'),
}
