"""Pure V3 coaching views. No storage, network, plan mutation or new physiological gates."""
from __future__ import annotations

from datetime import date, timezone, timedelta
from adaptive import reconcile

from build_athlete_context import as_float, clean_rows, is_run, recent
from metric_catalog import METRICS, QUESTIONS
from training_insights import abilities, race_outlook
from plan_rules import DISTANCE


def _day(value):
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError('日期必须为 YYYY-MM-DD')
    return value


def _history_context(context, records):
    # Archived days can supplement comparisons, never change current coverage/readiness.
    origin = context['baselines']['source']
    today = context['coverage']['as_of']
    merged = {}
    standalone = []
    for record in list(records) + [None]:
        if record is not None:
            if record.get('date', '') > today:
                continue
            rows = record.get('activities', [])
        else:
            rows = context['training_history']['activities']
        for row in rows:
            source = row.get('source_device') or row.get('source')
            if not source and record is not None and record.get('sources') != [origin]:
                continue
            if source and source != origin:
                continue
            ident = row.get('label_id') or row.get('labelId') or row.get('activityId')
            if ident:
                merged.setdefault(str(ident), {}).update(row)
            elif record is None:
                standalone.append(row)
    rows = clean_rows(list(merged.values()) + standalone, date.fromisoformat(today), timezone.utc, origin)
    return dict(context, training_history=dict(context['training_history'], activities=rows))


def _progression(context, phase, trends, execution):
    ready, restart = context['readiness'], context['restart']
    subjective = context['current_state']['subjective']
    holds, checks = [], []
    if ready['level'] == 'red' or restart['stage'] != 'resume':
        holds.append('先处理当前风险或完成停训重启。')
    if phase in ('taper', 'race_week'):
        holds.append('减量或比赛周不推进负荷。')
    if subjective.get('pain_review') or (as_float(subjective.get('pain_score')) or 0) > 0:
        holds.append('有疼痛反馈，先复核步态和疼痛变化。')
    if restart['confirm_gap']:
        checks.append('先确认活动空档是否为实际停训。')
    if not ready['quality_allowed'] or ready['level'] != 'green':
        checks.append('当日门控不支持进阶。')
    if execution.get('completion_rate') != 1 or execution.get('pending'):
        checks.append('先核对计划内训练是否按目标完成。')
    aerobic = trends['aerobic_pace_sec_km']
    if aerobic['status'] != 'observed':
        checks.append('缺少可比的有氧训练记录。')
    elif aerobic['delta'] > 0:
        checks.append('相近心率下配速变慢，先复核路线和疲劳。')
    if subjective.get('feels_normal') is not True or subjective.get('pain_score') != 0:
        checks.append('尚需确认体感如常且无疼痛。')
    recovery = trends['after_quality_recovery']
    if recovery['delta'] is None or recovery['delta'] < 0:
        checks.append('质量课次日恢复证据不足或有下降，暂不加量。')
    status = 'hold' if holds else 'review' if checks else 'eligible'
    return {'status': status, 'reasons': holds + checks or ['可进入进阶评估，不自动加量。'],
            'checkpoint': '核对实际完成、疼痛和次日恢复，再决定是否进阶。'}


def _limiter(trends, kind, execution):
    comparisons = {
        'aerobic_pace_sec_km': ('同心率配速变慢', '在相同路线复核轻松跑的配速和心率。'),
        'long_drift_bpm': ('长距离心率漂移增加', '复核长跑的前段强度、气温、补给与后程表现。'),
        'threshold_work_sec_km': ('阈值工作段配速变慢', '比较相同时长的节奏跑工作段和体感。'),
        'interval_work_sec_km': ('间歇工作段配速变慢', '核对同组距、同恢复方式下的后几组表现。'),
    }
    priority = {'full': 'long_drift_bpm', 'half': 'threshold_work_sec_km',
                '10k': 'threshold_work_sec_km', '5k': 'interval_work_sec_km'}.get(kind)
    if execution.get('completion_rate') is not None and execution['completion_rate'] < 1:
        return dict(code='adherence', title='计划和实跑存在差异', evidence=execution,
                    next_check='先核对换课、超量或漏课原因，不补堆训练。')
    for key in sorted(comparisons, key=lambda name: name != priority):
        if (trends[key]['delta'] or 0) > 0:
            title, check = comparisons[key]
            return dict(code=key, title=title, evidence=trends[key], next_check=check)
    return dict(code=None, title='暂无证据指向单一短板', evidence={},
                next_check='按原计划积累同类训练并记录体感。')


def diagnose(context, records=(), question='readiness', plan=None):
    if question not in QUESTIONS:
        raise ValueError('未知诊断问题')
    rule = QUESTIONS[question]
    today = context['coverage']['as_of']
    base = context['baselines']
    source = base['source']
    phase = next((w.get('phase') for w in (plan or {}).get('weeks', [])
                  if any(d['date'] == today for d in w['days'])), None)
    enriched = _history_context(context, records)
    trends = abilities(enriched, records)
    execution = {}
    if plan and plan.get('weeks') and all('is_fixed_slot' in d for w in plan['weeks'] for d in w['days']):
        window = base['by_days']['28']
        days = [d for w in plan['weeks'] for d in w['days'] if window['start'] <= d['date'] < today]
        report = reconcile({'weeks': [{'days': days}]}, enriched)
        execution = dict(completion_rate=report['completion_rate'], sample_count=report['verified_sessions'],
                         pending=len(report['sessions']) - report['verified_sessions'], window_days=28)
    kind = (plan or {}).get('race_type') or context.get('goal', {}).get('race_type')
    limiter = _limiter(trends, kind, execution)
    state = context['current_state']
    recovery = state['recovery']
    runs = [r for r in recent(context['training_history']['activities'], date.fromisoformat(today), 7) if is_run(r)]
    training = base['training']
    load = context['training_history']['training_load']
    evidence = []
    for key in rule['metrics']:
        extra = {}
        origin = source
        if key == 'recovery':
            if source == 'garmin':
                key = 'body_battery' if recovery.get('source') == 'garmin_body_battery' else 'training_readiness'
            value = as_float(recovery.get('recovery_percent', recovery.get('recoveryPercentage')))
            if source == 'garmin' and recovery.get('source') != METRICS[key]['source']:
                value = None
        elif key in ('sleep', 'hrv', 'resting_hr', 'stress'):
            obs = base.get('observations', {}).get(key, {})
            value = obs.get('latest')
            extra = {'baseline': obs.get('baseline'), 'observed_on': obs.get('date')}
        elif key == 'load_ratio':
            value = training['latest_load_ratio']
            last = load[-1] if load else {}
            extra = {'method': 'activity_derived' if last.get('derived') else last.get('method', 'device') if load else None}
        elif key in ('run_km', 'quality_count'):
            known = ('distance_km',) if key == 'run_km' else ('is_quality', 'intensity', 'session_type', 'type')
            complete = runs and 'activities' not in context['coverage']['missing'] and all(
                any(r.get(k) is not None for k in known) for r in runs)
            value = training['total_distance_km' if key == 'run_km' else key] if complete else None
            extra = {'window_days': 7, 'sample_count': len(runs)}
        elif key == 'completion_rate':
            value, extra = execution.get(key), execution
            origin = 'plan_and_activities'
        elif key in ('run_days', 'weighted_pace_sec_km'):
            valid = bool(runs) and 'activities' not in context['coverage']['missing']
            if key == 'weighted_pace_sec_km':
                valid = valid and training.get('pace_status') == 'observed'
            value = training.get(key) if valid else None
            extra = {'window_days': 7, 'sample_count': len(runs), 'basis': training.get('pace_basis')}
        elif key in ('aerobic_pace_sec_km', 'long_drift_bpm', 'threshold_work_sec_km', 'interval_work_sec_km'):
            row = trends[key]
            value = row['delta']
            extra = {'previous': row['previous'], 'current': row['current'], 'window_days': trends['window_days']}
        elif key == 'race_time':
            kind = (plan or {}).get('race_type') or context.get('goal', {}).get('race_type')
            outlook = race_outlook(enriched, {'race_type': kind}) if kind in DISTANCE else {}
            value = (outlook.get('forecast') or {}).get('median_sec')
            extra = {'sample_count': len(outlook.get('evidence', []))}
        else:
            value = as_float(state['subjective'].get(key))
            origin = 'self_report'
        meta = METRICS[key]
        missing = value is None
        comparable = not missing and (key not in ('resting_hr', 'hrv') or extra['baseline'] is not None)
        evidence.append({'metric': key, 'label': meta['label'], 'unit': meta['unit'], 'value': value,
                         'source': origin, 'field': meta['source'], 'missing': missing,
                         'missing_reason': meta['missing'] if missing else None, 'comparable': comparable,
                         'comparison_rule': meta['comparable'], **extra})
    ready = context['readiness']
    progression = _progression(context, phase, trends, execution)
    stop = any(f['code'] in ('medical_red_flag', 'gait_altering_pain') for f in context['risk_flags'])
    action = '停止训练，寻求专业评估。' if stop else {
        'rest_or_recovery': '先休息并重新评估风险。', 'keep_existing_plan': '仅保留已校验原课，先复核体感。',
        'downshift': '不新增质量课，按当日处方降档。', 'as_planned': '按当日校验后的计划执行。'}[ready['action']]
    return {'date': today, 'question': question, 'summary': rule['prompt'] + ' ' + action,
            'cycle_phase': phase, 'restart_stage': context['restart']['stage'],
            'limiter': limiter, 'execution': execution,
            'adaptation_stage': {'hold': 'recovery', 'review': 'base', 'eligible': 'progress'}[progression['status']], 'readiness': ready['level'],
            'progression': progression, 'evidence': evidence, 'boundaries': list(rule['boundaries']),
            'next_action': action, 'risk_codes': [f['code'] for f in context['risk_flags']]}


def goal_history(context, spec, history=(), records=()):
    today = context['coverage']['as_of']
    origin = context['baselines']['source']
    race_date = _day(spec['race_date']) if spec.get('race_date') else None
    target = spec.get('target_time_sec')
    if target is not None and (type(target) is not int or target <= 0):
        raise ValueError('目标秒数无效')
    enriched = _history_context(context, records)
    result = race_outlook(enriched, {'race_type': spec['race_type'], 'target_time_sec': target})
    # Only a verified result for this event can settle its criterion. A watch
    # time or a faster test provides context, never an official finish.
    kind = result['race_type']
    finishes = {as_float(r.get('official_net_sec')) for r in enriched['training_history']['activities']
                if r['date'] == race_date and is_run(r) and r.get('session_type') == 'race'
                and r.get('official_race_type') == kind and r.get('official_verified') is True}
    finishes = {v for v in finishes if v is not None and v > 0}
    seconds = next(iter(finishes)) if len(finishes) == 1 else None
    official = {'status': 'unknown' if seconds is None else 'met' if not target or seconds <= target else 'not_met',
                'seconds': seconds, 'gap_sec': seconds - target if seconds and target else None,
                'date': race_date, 'basis': 'official_net_sec', 'conflict': len(finishes) > 1}
    forecast = result['forecast'] or {}
    bounds = forecast.get('range_sec')
    status = 'insufficient_data'
    if bounds and target:
        status = 'behind' if target < bounds[0] else 'ahead' if target > bounds[1] else 'within_range'
    current = dict(date=today, source=origin, race_type=result['race_type'], race_date=race_date,
                   target_time_sec=target, status=status, median_sec=forecast.get('median_sec'),
                   range_sec=bounds, gap_sec=forecast.get('goal_gap_sec'), sample_count=len(result['evidence']),
                   official=official, evidence=result['evidence'],
                   criterion='net_time_at_most' if target else 'finish',
                   checkpoint=('已核对目标赛事正式净成绩。' if seconds else
                               '请核对比赛日期、项目和正式净成绩。' if race_date and race_date <= today else
                               result['checkpoint'] if target else '按完赛目标复核专项耐力和补给。'))
    fields = ('source', 'race_type', 'race_date', 'target_time_sec')
    previous = {_day(h['date']): {k: h.get(k) for k in current} for h in history
                if h['date'] < today and all(h.get(k) == current[k] for k in fields)}
    rows = [previous[d] for d in sorted(previous)]
    changes = []
    if rows:
        last = rows[-1]
        if (last.get('official') or {}).get('status', 'unknown') != official['status']:
            changes.append('目标赛事正式成绩已更新，请核对成绩来源。')
        if last['status'] != status:
            changes.append(f"目标评估：{last['status']} → {status}")
        if None not in (last['gap_sec'], current['gap_sec']):
            changes.append(f"与目标差距变化 {current['gap_sec'] - last['gap_sec']:+d} 秒（正数为变慢）。")
    return {'current': current, 'history': rows + [current], 'changes': changes}


_CHECKPOINTS = {'recovery': '复核睡眠、体感和同源恢复趋势。', 'load': '核对活动同步及实际负荷。',
                'pain': '复核疼痛是否加重或影响步态，警讯优先停训。', 'aerobic': '比较相似条件下的轻松跑。',
                'goal': '对照同距离比赛或计时测试。', 'adherence': '核对课表与实跑匹配。'}


def update_focus(context, items=(), event=None):
    today = context['coverage']['as_of']
    indexed = {}
    changes = []
    for item in items:
        key, status = item['key'], item['status']
        if key not in _CHECKPOINTS or key in indexed or status not in ('active', 'due', 'resolved', 'dismissed'):
            raise ValueError('关注项重复或无效')
        opened, updated = _day(item['opened_on']), _day(item['updated_on'])
        if not opened <= updated <= today:
            raise ValueError('不能回溯覆盖关注项')
        due = _day(item['review_on']) if item.get('review_on') else None
        if status == 'active' and due and due <= today:
            status = 'due'
            changes.append(key + ':due')
        log = [{'date': _day(entry['date']), 'action': entry['action']} for entry in item.get('events', [])
               if entry.get('action') in ('open', 'review', 'act', 'resolve', 'dismiss', 'reopen')]
        indexed[key] = dict(key=key, status=status, opened_on=opened, updated_on=updated, events=log,
                            review_on=due, checkpoint=_CHECKPOINTS[key])
    if event is not None:
        key, action = event['key'], event['action']
        if key not in _CHECKPOINTS:
            raise ValueError('未知关注点')
        old = indexed.get(key, {})
        allowed = ('open',) if not old else ('reopen',) if old['status'] in ('resolved', 'dismissed') else ('review', 'act', 'resolve', 'dismiss')
        if action not in allowed:
            raise ValueError('关注点状态不允许此操作')
        due = _day(event['review_on']) if event.get('review_on') else None
        if due and (due < today or action in ('resolve', 'dismiss')):
            raise ValueError('复核日期无效')
        status = {'resolve': 'resolved', 'dismiss': 'dismissed'}.get(action, 'due' if due == today else 'active')
        log = old.get('events', []) + [{'date': today, 'action': action}]
        indexed[key] = dict(key=key, status=status, opened_on=old.get('opened_on', today), updated_on=today, events=log,
                            review_on=due, checkpoint=_CHECKPOINTS[key])
        changes.append(key + ':' + action)
    suggestions = {}
    for flag in context.get('risk_flags', []):
        if flag.get('severity') not in ('high', 'medium'):
            continue
        code = flag['code']
        key = 'pain' if 'pain' in code or code == 'medical_red_flag' else 'load' if 'load' in code else 'recovery'
        if indexed.get(key, {}).get('status') in ('active', 'due'):
            continue
        suggestions[key] = dict(key=key, reason=code, checkpoint=_CHECKPOINTS[key],
                                action='reopen' if key in indexed else 'open')
    return {'date': today, 'items': list(indexed.values()), 'suggestions': list(suggestions.values()), 'changes': changes}


def adjustment(context, revision, decision='pending', review=None):
    if decision not in ('pending', 'confirmed', 'rejected'):
        raise ValueError('未知调课决定')
    if decision == 'confirmed' and (revision.get('valid') is not True or revision.get('requires_recheck') is not False or not revision.get('changes')):
        raise ValueError('调课仍需复核或没有变更')
    today = context['coverage']['as_of']
    changes = []
    sessions = []
    indexed = {s['date']: s for s in (review or {}).get('sessions', [])}
    fields = ('session_type', 'distance_km', 'duration_min', 'intensity', 'is_fixed_slot')
    for c in revision.get('changes', []):
        day = _day(c['date'])
        reason = c.get('reason')
        if reason not in ('医疗警讯，停训待评估', '不可训练或红灯', '停训重启，先核实状态', '晨检限制',
                          '近期已确认超量，保留课位并降低剂量', '抵扣近期额外跑量', '调整后长跑占比超限',
                          '调整后高强度占比超限', '撤销上次调整', '未来 7 天调整'):
            reason = '按已预览的课程变更复核'
        changes.append({'date': day, 'reason': reason,
                        **{side: {k: c[side].get(k) for k in fields} for side in ('before', 'after')}})
        if decision == 'confirmed' and day <= today:
            row = indexed.get(day, {})
            status = row.get('status', 'unknown') if row.get('planned') == c['after']['session_type'] else 'unknown'
            sessions.append({'date': day, 'status': status})
    status = 'pending'
    if decision == 'rejected' or not changes:
        status = 'not_applicable'
    elif sessions:
        status = 'observed' if all(s['status'] in ('completed', 'changed', 'missed', 'over', 'extra', 'short') for s in sessions) else 'insufficient_data'
    if status == 'observed' and len(sessions) < len(changes):
        status = 'pending'
    subjective = context['current_state']['subjective']
    feedback = {key: as_float(subjective.get(key)) for key in ('pain_score', 'fatigue_score')}
    after = bool(sessions) and max(row['date'] for row in sessions) == (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    outcome = 'not_assessed'
    if status == 'observed' and after:
        outcome = 'needs_review' if subjective.get('pain_review') or (feedback['pain_score'] or 0) > 0 or context['readiness']['level'] == 'red' else (
            'feedback_recorded' if any(v is not None for v in feedback.values()) else 'missing_feedback')
    follow = {'status': status, 'sessions': sessions, 'readiness': context['readiness']['level'],
              'remaining': len(changes) - len(sessions), 'feedback': feedback if after else {}, 'outcome': outcome, 'observed_on': today,
              'checkpoint': '对照调整后的实跑与次日体感；缺测不代表完成，变化不证明调课有效。'}
    return {'date': today, 'status': decision, 'changes': changes, 'follow_up': follow}
