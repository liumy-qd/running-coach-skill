# Running Coach V2 Schemas

## AthleteContext

结构化上下文的顶层字段：

```json
{
  "schema_version": "2.0",
  "as_of": "2026-08-01T08:00:00+08:00",
  "timezone": "Asia/Shanghai",
  "request_type": "daily-check",
  "windows": {"health_days": 7, "activity_days": 14},
  "sources": [{"name": "coros", "retrieved_at": "...", "status": "ok"}],
  "coverage": {"level": "high", "score": 0.9, "present": [], "missing": [], "stale": [], "conflicts": []},
  "baselines": {"sleep": {}, "hrv": {}, "resting_hr": {}, "stress": {}, "training": {}},
  "current_state": {"recovery": {}, "subjective": {}, "environment": {}},
  "fitness": {},
  "goal": {},
  "athlete": {},
  "standing_constraints": [],
  "coach_style": "",
  "preferences": {},
  "training_history": {},
  "risk_flags": [],
  "evidence": []
}
```

每个重要结论都应能回指 `evidence` 中的来源、字段、日期窗口和数值。缺失数据不能写成否定事实。

`risk_flags` 的 `severity` 分三档：`high` 触发 `red`，`medium` 参与降档，`low` 仅信息提示（如被动恢复数据缺失）、不参与 readiness 门控。分级语义见 `references/metrics.md`「数据缺失分级」。

`athlete`、`standing_constraints`、`coach_style` 与 `preferences` 来自本地运动员档案（`references/athlete-profile.md`），档案缺失时为空，不伪造。`coach_style` 是教练性格标签，`preferences` 是训练偏好三轴（目标取向/过程风格/训练量级），规则见 `references/coach-personas.md`：两者只影响文案表达与安全包络内的取档，不参与 readiness 评估与处方校验。

## TrainingPrescription

```json
{
  "schema_version": "2.0",
  "decision": "as_planned|downshift|rest_or_recovery|ask",
  "readiness": "green|yellow|red",
  "confidence": 0.0,
  "evidence_window": {"start": "yyyy-MM-dd", "end": "yyyy-MM-dd"},
  "observations": [],
  "inferences": [],
  "session": {"type": "easy_run", "purpose": "...", "duration_min": 30, "distance_km": null, "intensity": "easy", "pace_low": null, "pace_high": null, "hr_low": null, "hr_high": null, "rpe_low": 2, "rpe_high": 4, "steps": []},
  "stop_rules": [],
  "downshift_option": "...",
  "missing_data": [],
  "feedback_questions": [],
  "next_checkpoint": "...",
  "evidence": []
}
```

安全不变量：`red` 不得为质量课；实际风险触发的 `yellow` 不得为间歇、阈值或长距离。只有手表缺测时，`daily` 可保留与已校验计划完全一致的原课；医疗警讯必须包含停止和专业评估提示；任何处方都必须有停止规则和降级选项。

## TrainingPlan

多周训练计划（`build_training_plan.py` 产出，`validate_plan.py` 校验）。滚动地平线：远期给周轮廓，近两周给逐日课。

```json
{
  "schema_version": "2.0",
  "race_date": "yyyy-MM-dd",
  "race_name": "...",
  "race_type": "5k|10k|half|full",
  "target": {"time_sec": null, "note": "..."},
  "weeks": [
    {
      "week_start": "yyyy-MM-dd",
      "phase": "base|build|peak|taper|race_week|recovery",
      "target_km": 55.0,
      "quality_count": 2,
      "days": [
        {
          "date": "yyyy-MM-dd",
          "weekday": "周二",
          "session_type": "easy_run|interval|threshold|tempo|long_run|rest|race|strides",
          "is_quality": false,
          "is_fixed_slot": false,
          "duration_min": 40,
          "distance_km": 7.0,
          "intensity": "easy",
          "description": "轻松跑，可对话"
        }
      ]
    }
  ],
  "assumptions": ["起点周量 50km", "固定课：周二间歇"],
  "notes": []
}
```

以上为字段节选。可执行计划须每周包含七天，target_km 为训练里程，training_km 由逐日课反算，race_km 单列，total_km 为合计。比赛周标 race_week。质量课 hard_min 为实际工作段分钟数。is_fixed_slot 标识固定课位。展示可省略远期逐日内容，校验和同步须保留。计划级安全阈值见 `metrics.md`「计划级阈值」。


## V3 教练视图（兼容 V2 上下文）

- `diagnose` 按问题返回 `evidence[]`（字段、来源、单位、观测时间或窗口、缺失原因及可比性）、`limiter`、`progression` 与下一次核对。`cycle_phase` 是周期，`restart_stage` 是重启，`adaptation_stage` 为基础、恢复或可评估进阶，均不能替代当日 `readiness`。`training.weighted_pace_sec_km` 只统计有正距离和时长的成对样本；`pace_status` 标注 observed、partial、missing 或 incompatible，计时口径混杂时不合并。
- `goal-history.current` 的 `range_sec` 和 `median_sec` 是同距离实测摘要，并非预测或正式成绩。目标赛事当日、`session_type=race`、`official_race_type` 与目标相同、`official_verified=true` 且提供正的 `official_net_sec` 才能判定 `official.status`；未核实或互相冲突的净成绩为 unknown。不要由移动时间或设备预测填充这三个字段。
- `focus.items[].events` 只记录操作和日期，`act` 记录已采取行动，`review_on` 为复核日；到期不自动关闭。`suggestions` 是尚未采纳的候选。`goal-history` 与 `focus` 可传 `use_saved: true` 只读本地状态，`persist: true` 才会更新。
- `adjustment.follow_up` 的 `sessions` 为已到期课次，`remaining` 为尚未到期课次数。执行和次日反馈分别记为 `status` 和 `outcome`；没有次日反馈不能推断有效。确认仅限 `adjust` 返回的原始版本和差异，不能用 `adjustment` 代替 `apply`。
