"""Audit and compact figures for the construction resource study."""
from dataclasses import asdict
import json

from lstdt.io import read_json,atomic_write_json,sha256
from .construction import readWorkState
from .construction_runner import readWorkPlan
from .spec import methods
from .report import labels,colors


def plain(value):
    return json.loads(json.dumps(value))


def classifyClosureEntries(result, cycle_seconds, step_length):
    """Retain raw entry flags, separating the activation-step clearing transient.

    A vehicle already inside a junction may finish its movement after lane
    permissions close. Only that first step, during setup and before productive
    work, is accepted; later entries or work-zone occupancy still fail.
    """
    trace=result['work_project']['trace']
    offset=result['work_project']['state']['time']-cycle_seconds
    entries=result['closure']['entry_violations']
    for event in entries:
        absolute=offset+event['time']
        previous=[row for row in trace if row['time']<=absolute]
        phase=previous[-1] if previous else None
        closed=[row for row in result['closure']['transitions'] if row['closed'] and row['time']<=event['time']]
        if (phase is None or phase['phase']!='setup' or not closed
                or abs(event['time']-closed[-1]['time']-step_length)>1e-7):
            raise ValueError('Vehicle entered a closed work zone beyond the initial clearing step')
        if any(row['phase']=='work' and row['occupied'] for row in trace):
            raise ValueError('Productive work began with an occupied site')
    return {'raw_entry_flags':len(entries),'initial_clearing_entries':len(entries)}


def verifyConstructionResults(runner, rows):
    runner.verifyFrozen()
    worlds=read_json(runner.output/'worlds.json')
    if len(rows)!=len(worlds)*len(methods) or {(r['world'],r['method']) for r in rows}!={(w['name'],m) for w in worlds for m in methods}:
        raise ValueError('Incomplete construction comparison')
    forecast_jobs=0;entry_jobs={}
    for folder in (runner.output/'llm').iterdir():
        forecast=read_json(folder/'forecast.json')
        for name,expected in forecast['job_hashes'].items():
            if sha256(runner.output/name)!=expected:raise ValueError('Forecast output changed')
            result=read_json(runner.output/name)
            entry_jobs[name]=classifyClosureEntries(result,runner.settings['simulation']['end'],runner.settings['simulation']['step_length'])
            if result['controller']=='forecast' and (not result['use_actuated'] or result['network_controller']!='adaptive'):
                raise ValueError('Forecast control substituted')
            forecast_jobs+=1
        for option in forecast['options']:
            readWorkPlan(option['plan']).validate(runner.newProject().model)
            for sample in option['samples']:
                outcomes=[read_json(runner.output/name) for name in sample['jobs']]
                hours=sum(row['total_burden'] for row in outcomes)/3600
                cost_matches = runner.scheduling or abs(outcomes[-1]['work_project']['state']['extra_cost']-sample['total_cost']) <= 1e-7
                if abs(hours-sample['traffic_hours'])>1e-7 or not cost_matches:
                    raise ValueError('Forecast traffic/cost totals differ')
                state = outcomes[-1]['work_project']['state']
                remaining = max(0,runner.newProject().model.total_work-state['completed_work'])
                if abs(remaining-sample['remaining_work'])>1e-7 or state['finished_at']!=sample['finished_at']:
                    raise ValueError('Forecast completion evidence differs')
                if sum(row['unfinished'] for row in outcomes)!=sample['unfinished'] or sum(row['intended'] for row in outcomes)!=sample['intended']:
                    raise ValueError('Forecast request counts differ')
            feasible = all(sample['remaining_work']<1e-7 and (runner.scheduling or sample['total_cost']<=runner.settings['planning']['budget']+1e-7) for sample in option['samples'])
            if option['feasible']!=feasible:raise ValueError('Forecast feasibility differs')
            mean=option['mean'];count=len(option['samples'])
            for key in ['traffic_hours','unfinished','intended','remaining_work'] + ([] if runner.scheduling else ['new_cost','total_cost']):
                if abs(mean[key]-sum(row[key] for row in option['samples'])/count)>1e-7:raise ValueError('Forecast mean differs')
            adjustment = 0. if runner.scheduling else forecast['cost_weight']*mean['new_cost']
            if abs(mean['score']-mean['traffic_hours']-adjustment)>1e-7:
                raise ValueError('Cost weight or sunk cost accounting mismatch')
    for row in rows:
        world=next(w for w in worlds if w['name']==row['world'])
        if len(row['periods'])!=len(world['periods']):raise ValueError('Missing operating cycle')
        project=runner.newProject();total=completed=intended=0
        for index,stage in enumerate(row['periods'],1):
            expected_review=row['method'] in ['long_only','coupled'] and index in runner.settings['planning']['reviews'] and project.state.finished_at is None
            if bool(stage['decision'])!=expected_review:raise ValueError('Missing or extra planning opportunity')
            if expected_review:
                folder=runner.output/'llm'/stage['decision']
                forecast=read_json(folder/'forecast.json');selection=read_json(folder/'selection.json')
                option=next(o for o in forecast['options'] if o['id']==selection['selected'])
                if not option['feasible'] or stage['action']!=option['id']:raise ValueError('Invalid selected construction plan')
                evidence=read_json(folder/'evidence.json')
                if evidence['state']!=plain(asdict(project.state)):raise ValueError('Review used different construction state')
                project.commit(readWorkPlan(option['plan']))
            if stage['state_before']!=plain(asdict(project.state)) or stage['plan']!=plain(asdict(project.plan)):
                raise ValueError('Construction commitment does not match actual execution')
            path=runner.output/stage['outcome']
            if sha256(path)!=path.with_suffix('.sha256').read_text().strip():raise ValueError('Actual output changed')
            result=read_json(path);requests=read_json(runner.output/world['periods'][index-1])['requests']
            if result['controller']!=methods[row['method']]:raise ValueError('Actual control substituted')
            ledger=result['trips']
            if set(ledger['requests'])!={r['id'] for r in requests}:raise ValueError('Request population changed')
            for request in requests:
                recorded=ledger['requests'][request['id']]
                if recorded['due']!=request['due'] or recorded['od_index']!=request['od_index']:raise ValueError('Unpaired demand')
            burden=sum(ledger['arrivals'].get(r['id'],runner.settings['simulation']['end'])-r['due'] for r in requests)
            if abs(burden-result['total_burden'])>1e-6:raise ValueError('Traffic ledger mismatch')
            entry_jobs[stage['outcome']]=classifyClosureEntries(result,runner.settings['simulation']['end'],runner.settings['simulation']['step_length'])
            for decision in result['short_decisions']:
                if not decision['all_branch_starts_identical'] or decision['scores'][decision['action']]!=min(decision['scores'].values()):
                    raise ValueError('Short forecast selection/isolation failed')
            state=readWorkState(result['work_project']['state'])
            if state.completed_work<project.state.completed_work or state.completed_work>project.model.total_work+1e-7 or (not runner.scheduling and state.extra_cost<project.state.extra_cost):
                raise ValueError('Nonmonotonic progress or spending')
            if state.time!=index*project.model.cycle_seconds:raise ValueError('Project clock mismatch')
            if any(t['phase']=='work' and t['occupied'] for t in result['work_project']['trace']):raise ValueError('Work began before clearing traffic')
            project.state=state;total+=burden/3600;completed+=result['completed'];intended+=result['intended']
        if project.state.finished_at is None or (not runner.scheduling and row['cost']>runner.settings['planning']['budget']):raise ValueError('Project/budget condition failed')
        if abs(total-row['traffic_hours'])>1e-7 or (completed,intended)!=(row['completed'],row['intended']) or (not runner.scheduling and project.state.extra_cost!=row['cost']):
            raise ValueError('Summary totals differ')
        if row['finished_at']!=project.state.finished_at:raise ValueError('Summary completion time differs')
    return {'passed':True,'world_method_cells':len(rows),'forecast_job_references':forecast_jobs,
            'unique_raw_entry_flags':sum(value['raw_entry_flags'] for value in entry_jobs.values()),
            'initial_clearing_entries':sum(value['initial_clearing_entries'] for value in entry_jobs.values()),
            'scope':'Frozen inputs, LLM receipts, paired demand, traffic accounting, progress continuity and actual short decision isolation.'}


def buildConstructionReport(runner):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import numpy as np
    rows=read_json(runner.output/'results.json');verification=verifyConstructionResults(runner,rows)
    if runner.scheduling:return buildSchedulingReport(runner,rows,verification)
    destination=runner.output/'report';destination.mkdir(exist_ok=True)
    weight=runner.settings['construction']['cost_weight'];cycle=runner.settings['simulation']['end']
    summary=[{k:v for k,v in row.items() if k!='periods'} for row in rows]
    for row in summary:row['score']=row['traffic_hours']+weight*row['cost']
    atomic_write_json(destination/'summary.json',summary);atomic_write_json(destination/'verification.json',verification)
    world_names=list(dict.fromkeys(row['world'] for row in rows))
    fig,axes=plt.subplots(2,len(world_names),figsize=(5*len(world_names),7),squeeze=False,layout='constrained')
    for column,name in enumerate(world_names):
        group={row['method']:row for row in rows if row['world']==name}
        curves={}
        for method,row in group.items():
            times=[];burdens=[];cost_times=[];costs=[];elapsed=0
            for index,stage in enumerate(row['periods']):
                result=read_json(runner.output/stage['outcome'])
                times.extend(index+t[0]/cycle for t in result['trace'])
                burdens.extend(elapsed+t[1]/3600 for t in result['trace']);elapsed+=result['total_burden']/3600
                trace=[{'time':index*cycle,'extra_cost':stage['state_before']['extra_cost']}]+result['work_project']['trace']+[{'time':(index+1)*cycle,'extra_cost':result['work_project']['state']['extra_cost']}]
                cost_times.extend(t['time']/cycle for t in trace);costs.extend(weight*t['extra_cost'] for t in trace)
            curves[method]=(np.array(times),np.array(burdens),np.array(cost_times),np.array(costs))
        for line,(method,baseline) in enumerate([('long_only','fixed'),('coupled','short_only')]):
            ax=axes[line,column];times,burdens,cost_times,costs=curves[method]
            base_times,base_burdens,_,_=curves[baseline]
            savings=np.interp(times,base_times,base_burdens)-burdens
            ax.plot(times,savings,label='Avoided traffic burden',color=colors[method])
            ax.plot(cost_times,costs,label='Extra resource cost × weight',color='#a84f33',ls='--')
            ax.axhline(0,color='#aaa',lw=.7)
            ax.set(title=f'{name} / {labels[method]}',xlabel='Representative operating cycles',ylabel='Vehicle-hour equivalents')
            ax.legend(fontsize=8)
    fig.savefig(destination/'cost_benefit.png',dpi=160);plt.close(fig)
    fig,axes=plt.subplots(1,3,figsize=(13,4.8),layout='constrained')
    for index,method in enumerate(methods):
        group=[row for row in summary if row['method']==method]
        for ax,key in zip(axes,['traffic_hours','cost','score']):
            ax.plot(range(len(group)),[row[key] for row in group],marker='o',label=labels[method],color=colors[method])
            ax.set(xticks=range(len(group)),xticklabels=world_names)
            ax.tick_params(axis='x',rotation=15)
    for ax,title in zip(axes,['Traffic burden (vehicle-hours)','Extra investment (relative units)','Traffic + weighted investment']):ax.set_title(title)
    axes[0].legend(fontsize=8);fig.savefig(destination/'results.png',dpi=160);plt.close(fig)
    text='# CASE D：施工资源投入与交通代价\n\n'
    text+='五组完成同一工程。固定、原生、仅短期采用正常施工；仅长期和耦合的每次工程方案由会话LLM依据当时证据提出，仿真后解释并选择。\n\n'
    text+='| 场景 | 方法 | 交通负担 车辆小时 | 完成/请求 | 额外投入 | 综合代价 | 完工周期时刻 | 碰撞/teleport |\n|---|---|---:|---:|---:|---:|---:|---:|\n'
    for row in summary:
        text+=f"| {row['world']} | {labels[row['method']]} | {row['traffic_hours']:.2f} | {row['completed']}/{row['intended']} | {row['cost']:.3f} | {row['score']:.2f} | {row['finished_at']/cycle:.3f} | {row['collisions']}/{row['teleports']} |\n"
    text+='\n![Comparison](results.png)\n\n![Cost and avoided loss](cost_benefit.png)\n\n'
    text+=f'成本换算系数λ={weight:g}车辆小时/相对投资单位；共同工程费用{runner.settings["construction"]["common_cost"]:g}单列，不参与组间差额。上述是条件性的模型代价，不是真实货币损失。成本—收益曲线分别使用相同交通控制下的正常施工参照：仅长期对比fixed，耦合对比short_only。交点是事后累计比较，不是预先已知的投资时机。\n\n'
    text+='各周期内部交通连续，周期之间作为独立代表交通样本重新启动；工程进度与支出持续。昼夜需求块为代表性窗口，不声称一个仿真周期等于真实24小时。未完成交通请求仍计入截止时刻负担，普通碰撞与teleport未作排除。\n\n## 施工设计参数\n\n```json\n'+json.dumps(runner.settings['construction'],ensure_ascii=False,indent=2)+'\n```\n\n## 会话LLM决策\n\n'
    for folder in sorted((runner.output/'llm').iterdir()):
        proposal=read_json(folder/'proposal.json');selection=read_json(folder/'selection.json')
        text+=f"### {folder.name} → {selection['selected']}\n\n{proposal['analysis']}\n\n{selection['rationale']}\n\n"
    (destination/'RESULTS.md').write_text(text)
    return str(destination/'RESULTS.md')


def buildSchedulingReport(runner, rows, verification):
    """Publish physical scheduling outcomes without monetary quantities."""
    import matplotlib.pyplot as plt
    destination=runner.output/'report';destination.mkdir(exist_ok=True)
    cycle=runner.settings['simulation']['end']
    summary=[{k:v for k,v in row.items() if k!='periods'} for row in rows]
    for row,source in zip(summary,rows):
        closure_seconds=0.
        for stage in source['periods']:
            outcome=read_json(runner.output/stage['outcome'])
            trace=outcome['work_project']['trace']+[{'time':stage['period']*cycle,'phase':'open'}]
            closure_seconds+=sum(right['time']-left['time'] for left,right in zip(trace,trace[1:]) if left['phase']!='open')
        row['closure_seconds']=closure_seconds
        row['score']=row['traffic_hours']
    atomic_write_json(destination/'summary.json',summary)
    atomic_write_json(destination/'verification.json',verification)
    world_names=list(dict.fromkeys(row['world'] for row in rows))
    fig,axes=plt.subplots(1,3,figsize=(13,4.8),layout='constrained')
    for method in methods:
        group=[row for row in summary if row['method']==method]
        for ax,key,scale in zip(axes,['traffic_hours','finished_at','closure_seconds'],[1,cycle,60]):
            ax.plot(range(len(group)),[row[key]/scale for row in group],marker='o',label=labels[method],color=colors[method])
            ax.set(xticks=range(len(group)),xticklabels=world_names)
            ax.tick_params(axis='x',rotation=15)
    for ax,title in zip(axes,['Traffic burden (vehicle-hours)','Completion (representative cycles)','Road closure (minutes)']):ax.set_title(title)
    axes[0].legend(fontsize=8);fig.savefig(destination/'results.png',dpi=160);plt.close(fig)
    text='# CASE D: construction scheduling and traffic control\n\n'
    text+='All groups complete the same maintenance work with one crew package and at most 900 seconds of work-zone time per cycle. Planning selects permitted work windows using future traffic simulations.\n\n'
    text+='| Scenario | Method | Traffic burden (vehicle-hours) | Completed/requested | Completion (cycles) | Closure (minutes) | Collisions/teleports |\n|---|---|---:|---:|---:|---:|---:|\n'
    for row in summary:
        text+=f"| {row['world']} | {labels[row['method']]} | {row['traffic_hours']:.3f} | {row['completed']}/{row['intended']} | {row['finished_at']/cycle:.3f} | {row['closure_seconds']/60:.3f} | {row['collisions']}/{row['teleports']} |\n"
    text+='\n![Comparison](results.png)\n\nTraffic resets between representative cycles; construction progress persists. These are paired mechanism cases, not independent replications. Forecast samples are decision inputs, not actual experimental repeats.\n'
    for folder in sorted((runner.output/'llm').iterdir()):
        proposal=read_json(folder/'proposal.json');selection=read_json(folder/'selection.json')
        text+=f"\n## {folder.name}: {selection['selected']}\n\n{proposal['analysis']}\n\n{selection['rationale']}\n"
    (destination/'RESULTS.md').write_text(text)
    return str(destination/'RESULTS.md')
