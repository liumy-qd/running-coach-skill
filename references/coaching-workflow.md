# 训练计划、复盘与同步

从 Skill 根目录运行 `python3 scripts/coach.py 操作 --input 输入.json`。输入是 JSON 对象，也能从 stdin 传入，load、undo 不需要输入。真实数据优先走管道，不把真实 bundle 放进示例或仓库。合成示例见 `examples/coaching.json`。

## 1. 制定或查看计划

1. 首先使用 load 查看已保存的本地当前版本。首次使用没有计划时，直接从用户需求和手表记录构造 spec。介绍功能、做排查或仅询问建议时不要保存计划。
2. generate 输入 `{"spec":{...},"bundle":{...},"complete_28d":true}`。spec 参考 plan-spec.json。race_type 支持 5k、10k、half、full。固定课 type 接受中英文，available_days 用周一至周日的中文名称，默认周二至周日。只在确实取齐 28 天活动时允许省略 start_week_km 并声明 complete_28d。缺少跑量、目标日期或可跑日会影响方案时先问。设定强度前检查 threshold_pace_sec_km、easy_pace_sec_km 和类似训练。目标仅用于比赛与专项课的参考配速。
3. 读取 valid、errors、notes，若冲突，保留固定课并减少可选质量课后重算。仍无法通过时解释具体冲突，不输出未验证课表。以本地时间为准，展示近期逐日课、远期周量和关键课，分别写明训练里程、比赛里程和合计。已过去的周只作历史参考。
4. 用户确定采用时 save 输入 `{"plan":生成结果中的plan}`。保存至本机 ~/.running-coach/active-plan.json，RUNNING_COACH_HOME 可替换目录。load 返回 base、revisions、current。undo 撤销最近一次本地变更，不能撤销已写入手表平台的内容。

## 2. 跑后与每周对账

- daily 输入 bundle，可附 plan，默认读取已保存的本地课表。返回 action 是校验后的当日上限，checked 包含校验结果。若当天已有训练记录，转入对账，不追加训练。纯缺测时原定轻松跑、间歇或长距离可照原课保留，体感出现异常时按规则调整。没有活动记录不自动视为漏课。仅用户明确反馈体感如常且无疼痛时，传入 `bundle.subjective.feels_normal: true`，供近期负荷充足但被动指标缺失的场景复核质量课。
- review 输入 bundle，可附 plan，省略时读取本地计划。use_archive 为 true 时读取 90 天瘦身档案，按活动标识去重，优先使用已记录的当天处方。历史档案不作为今天已同步的凭据。按固定课与自主课分别列出实际距离、时长、强度与完成情况。只有明确知道当日记录完整且已结束，才把日期放进 observed_dates。没有数据是 unknown，确认未跑是 missed。
- 同日多个活动默认 confirm_match。先问是否同一堂课，确认后用 assignments 将每个活动 ID 映射到计划日期，可处理分段记录或跨午夜。不要展示内部 ID。completed 为核实后完成，short 为少跑，over 为超量，changed 为换课，extra 为额外训练，unverified 为依据不足。执行率分母只包含情况明确的应跑课。优先核对距离、时长、训练目的和主观感受。归档时按来源与活动标识保存，单次复盘需提供 analysis.activity.labelId。
- adjust 在 review 输入上可加 horizon 为 7 或 14，unavailable 为不可跑日期。伤病或停训信息写 bundle.subjective，可用 break_days、injury_break、pain_days、pain_worsening、pain_affects_gait、pain_score、fatigue_score、rpe。区分没有记录和已确认停训。先展示 revision.changes 的原安排、变化和原因。暂停或降低剂量，不把漏课塞到次日。天气与临时出差只在有明确信息时输入。出现警讯优先停止和专业评估。
- `adjust` 不传 `plan` 才会针对本地已保存版本登记预览；内联计划仅试算。先展示变更前后课量、日期、理由与限制，取得对本次预览的明确确认。`apply` 输入 `{"revision":原样返回的变更对象,"preview_id":"本次预览标识","confirm":true}`，仅当 valid 为真、存在变更且不要求复核时可应用。重新预览、应用、切换版本或撤销会使旧预览失效；篡改或重放一律拒绝。原始长期计划保留。滚动调课只做降量或休息，重排长期阶段、提升跑量或改比赛日须重新 generate 和 save。调课不会改动已完成记录。下次晨检重新审核当日训练。
- 先比较 context.readiness 与当前日课，再生成单次处方，始终经 validate_prescription 校验。quality_allowed 为 false 时不得新增或加码质量课或长距离。已有计划只有经 daily 精确匹配原课并通过校验才可保留。stop_only 为 true 时只输出停止和专业评估。输出后按 data-archive.md 归档。

### V3 诊断、历史与回看

合成输入 `examples/coaching-v3.json` 可分别传给 `diagnose`、`goal-history`、`focus`。这些操作及 `adjustment` 可传 `bundle` 或已有 `context`。训练记录 `records` 与评估快照 `history` 不是同一对象。

- `diagnose` 输入 `question`（默认 `readiness`），可附 `plan`。`scripts/metric_catalog.py` 的 `QUESTIONS` 将问题映射到证据与解释边界，`METRICS` 列出语义、单位、来源、缺失和可比性。按 `missing` 和 `comparable` 解读，不跨设备、量表或推导方法比较。带 bundle 的 `generate` 成功后同时给出 `diagnosis`。区分 `cycle_phase`（课表周期）、`adaptation_stage`（训练适应）、`restart_stage`（停训重启）、`readiness`（今日门控）。`progression` 只提供复核依据，不自动提高剂量。
- `goal-history` 输入 `spec`、可选 `history`，返回 `current`、`history` 和 `changes`。同来源、项目、比赛日期、目标秒数的记录才可比较，同日覆盖；`gap_sec` 为实测中位数减目标，正值表示更慢。缺少实测时不承诺达标。
- `focus` 可传 `items` 和 `event`。例如 `{"key":"recovery","action":"open","review_on":"2026-12-31"}`。到期标 `due`，按本人反馈 `review`、`resolve` 或 `dismiss`，关闭后可 `reopen`。关注点不是诊断，关闭关注点不消除当天安全门控。
- `goal-history` 和 `focus` 默认不写盘；经授权传 `persist: true` 才以本地状态为准，按来源读写 `$RUNNING_COACH_HOME/coaching-v3.json`（默认 `~/.running-coach/`），不存 bundle、个人档案或事件自由文本。`use_archive: true` 仅用于补充历史证据，不改当天灯色。
- `adjustment` 不传 revision 时，读取最近一次已应用的本地变更并按当前课表对账；传 `revision`、`decision`（`pending`、`confirmed` 或 `rejected`）及可选 `review` 时仅作纯计算，不会写入计划。看 `follow_up` 中的实跑状态和下一检查点；未到期、记录缺失或匹配不明不能算执行成功，更不能归因于调课。

## 3. 训练效果、比赛目标和策略

- insights 输入 bundle，建议 use_archive 为 true。近 28 天对比此前 28 天，另看 8 个滚动周。用同一来源的均心相近跑步评估有氧变化。阈值和间歇只用真实工作段均速 work_pace_sec_km；长跑 drift_bpm 来自可比条件的心率漂移。缺失不从整堂课均速推算。恢复看质量课次日记录，耐受性对照跑量、疲劳与疼痛。注明样本数、温度、爬升、路线和停表等混杂因素，不据相关性断言训练因果。
- race 输入 bundle、spec，可附 analyze_laps.py 的 analysis。活动应有 session_type 为 race 或 time_trial、distance_km 和不扣暂停的 elapsed_sec。只有可比的同距离记录才给个人观测范围。数据不足可试算目标分段，明确它不代表完赛预测。没有校准样本不输出达标概率。
- spec 可提供 course、weather、fueling 和 scenarios。每个情景写 name、time_sec、extra_sec_per_km、stop_seconds。默认给目标和保守两案，明确额外用时为假设，全程 stop_seconds 按距离均摊。可传 segments 数组（from_km、to_km、extra_sec_per_km）试算特定路段损失，stations 数组（km、seconds）按经过补给站时累加，避免重复计算。结合赛道和已知补给站修正执行点。没有可靠依据不自动给高温、坡度或补给损失赋值。补充主要短板和下一次验证方式。

## 4. 高驰日历

仅在用户明确要求同步时进入此流程。MCP 本地服务只做计划与分析，同步走 CLI。使用今天的 bundle 与完整、已校验的 plan。先核对高驰个人时区、登录账户、实时目录、当前日程和计划库。日程修改须通过详情确认是独立课还是计划课，按实时工具说明用 updateScheduledWorkout 或 updateTrainingPlan，提供前后差异并单独确认，禁止把修改当成新建。

1. sync 输入 bundle、plan。单次课加 date（YYYY-MM-DD），整周期不传 date。第一次只查询日程或计划库，返回 preview。已调课的本地版本需要先复核完整计划，禁止拿旧计划代替。整周期要求 4–16 周且在 14 天内开始，单次课限 90 天内。
2. 向用户展示日期、既有安排、重叠风险和待写课表。轻松跑按距离，质量课按时间段，热身与放松已计入。预览会使用高驰心率区间，必须核对是否符合个人区间及处方，本人未确认不得发送。不要展示内部标识。计划会从开始日生效。
3. 用户明确确认本次具体内容后，原输入附加返回的 approval_id 再调用 sync。重叠或无法排除冲突时额外确认才传 acknowledge_overlap 为 true。确认绑定本次预览及已有日程。日程或内容改变则重新预览。每次只创建一个计划或一堂课。
4. 写后回读。observed_after_write 表示回读出现了新的同名条目，仍须核对详情。uncertain、pending、already_attempted 时禁止自动重发，先核对真实日历。~/.running-coach/sync 只保留操作摘要标识和状态，不保存账号、授权信息或原始返回。机器切换、日历手工变更时优先看平台实际数据。
