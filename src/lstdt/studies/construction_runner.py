"""Resource-planning study using the shared jobs, configuration and LLM handoffs."""
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
import json

from lstdt.io import atomic_write_json,read_json,sha256
from .runner import StudyRunner,contentHash,exclusiveRun
from .construction import readWorkModel,WorkPlan,readWorkState,ConstructionProject
from .demand import fitObserved,observedPaths,sampleFutures
from .llm import requireProposal,requireSelection,freezePacket
from .spec import methods,checkKeys,identifier


def readWorkPlan(value):
    checkKeys(value,['crews','windows'])
    return WorkPlan(value['crews'],tuple(tuple(row) for row in value['windows']))


class ConstructionStudyRunner(StudyRunner):
    @property
    def scheduling(self):
        return self.settings['construction'].get('mode') == 'scheduling'

    def newProject(self):
        work = self.settings['construction']
        return ConstructionProject(readWorkModel(work['model']),readWorkPlan(work['normal_plan']))

    def workJob(self, period, controller, project, actual=False, end=None):
        request = self.job(period,self.settings['planning']['initial_state'],controller,actual=actual,end=end)
        work = self.settings['construction']
        request['work_project'] = {'model':work['model'],'normal_plan':work['normal_plan'],
            'plan':asdict(project.plan),'state':asdict(project.state),'closed_edges':work['closed_edges']}
        bins=len(read_json(self.output/'assets/shape.json'))
        counts=[2.]*bins
        for path in self.history:
            for row in read_json(path)['requests']:
                index=min(bins-1,int(row['due']/self.settings['simulation']['departure_end']*bins))
                counts[index]+=1
        request['arrival_calendar']=[value/sum(counts)*bins for value in counts]
        request['fingerprint'] = contentHash({'base':request['fingerprint'],'work_project':request['work_project'],
                                             'arrival_calendar':request['arrival_calendar']})
        request['output'] = str(self.output/'jobs'/f"{request['fingerprint']}.json")
        return request

    def smoke(self, seconds=600):
        with exclusiveRun(self.output):
            self.verifyFrozen()
            period=self.output/read_json(self.output/'worlds.json')[0]['periods'][0]
            requests=[self.workJob(period,controller,self.newProject(),actual=True,
                      end=min(seconds,self.settings['simulation']['end'])) for controller in set(methods.values())]
            outcomes=self.executeJobs(requests)
            if any(row['closure']['entry_violations'] for row in outcomes):raise ValueError('Illegal work-zone entry')
            result={'purpose':'construction engineering preflight only','jobs':len(outcomes),'passed':True}
            atomic_write_json(self.output/'smoke.json',result)
            return result

    def submitProposal(self, review_id, path):
        identifier(review_id);self.verifyFrozen()
        folder = self.output/'llm'/review_id
        if (folder/'accepted.json').exists():raise ValueError('Proposal already frozen')
        evidence = read_json(folder/'evidence.json');proposal=read_json(path)
        checkKeys(proposal,['author','evidence_sha256','analysis','options'])
        if not proposal['author'].strip() or not proposal['analysis'].strip():raise ValueError('LLM authorship and reasoning required')
        if proposal['evidence_sha256'] != sha256(folder/'evidence.json'):raise ValueError('Stale proposal evidence')
        names = set()
        for option in proposal['options']:
            checkKeys(option,['id','plan','rationale']);identifier(option['id'])
            if option['id']=='hold' or option['id'] in names:raise ValueError('Reserved or duplicate option')
            names.add(option['id'])
            if not option['rationale'].strip():raise ValueError('Specific rationale required')
            readWorkPlan(option['plan']).validate(readWorkModel(evidence['model']))
        atomic_write_json(folder/'proposal.json',proposal)
        atomic_write_json(folder/'accepted.json',{'networks':{},'hashes':{
            str(p.relative_to(self.output)):sha256(p) for p in [folder/'proposal.json',folder/'evidence.json']}})
        return {'accepted':review_id,'options':len(proposal['options'])+1}

    def review(self, world_index, stage, controller, project, past_periods, past_outcomes, remaining):
        sources=observedPaths(self.history,past_periods,self.settings['forecast']['history_periods'])
        review_id=f'w{world_index}_p{stage}_{controller}'
        if past_outcomes:
            operating=[self.output/row['outcome'] for row in past_outcomes]
        else:
            jobs=[self.job(path,self.settings['planning']['initial_state'],'fixed',actual=True) for path in self.history]
            self.executeJobs(jobs);operating=[Path(row['output']) for row in jobs]
        packet={'review':review_id,'scope':'Historical and completed cycles only; future actual demand is withheld.',
            'state':asdict(project.state),'plan':asdict(project.plan),'model':asdict(project.model),
            'remaining_cycles':remaining,'controller':controller,
            'closed_edges':self.settings['construction']['closed_edges'],
            'observations':[{'path':str(path.relative_to(self.output)),'sha256':sha256(path)} for path in sources],
            'operating_evidence':[{'path':str(path.relative_to(self.output)),'sha256':sha256(path),
                'metrics':{k:v for k,v in read_json(path).items() if k not in ['trips','short_decisions','trace','emission_trace']}} for path in operating]}
        if not self.scheduling:
            packet.update(budget=self.settings['planning']['budget'],cost_weight=self.settings['construction']['cost_weight'])
        else:
            packet['objective']='Minimize remaining traffic vehicle-hours; finish the same work by the common deadline. Crew capacity and maximum window time per cycle are fixed.'
        proposal=requireProposal(self,review_id,json.loads(json.dumps(packet)))
        options=[{'id':'hold','plan':asdict(project.plan),'rationale':'Keep the existing resource and work schedule.'}]+proposal['options']
        bins=len(read_json(self.output/'assets/shape.json'))
        model=fitObserved(sources,len(read_json(self.output/'assets/catalog.json')),self.settings['simulation']['departure_end'],bins)
        samples=self.settings['forecast']['samples']
        futures=sampleFutures(model,self.settings['forecast']['seed']+world_index*1000+stage,samples*remaining,self.settings['simulation']['departure_end'])
        paths=[]
        for index,period in enumerate(futures):
            path=self.output/'forecasts'/f'{review_id}_{index}.json';freezePacket(path,period);paths.append(path)
        branches=[]
        for option in options:
            for sample in range(samples):
                candidate=deepcopy(project);candidate.commit(readWorkPlan(option['plan']))
                branches.append({'option':option['id'],'sample':sample,'project':candidate,'burden':0.,'unfinished':0,
                                 'intended':0,'jobs':[],'cycles':[]})
        for index in range(remaining):
            requests=[self.workJob(paths[branch['sample']*remaining+index],controller,branch['project']) for branch in branches]
            outcomes=self.executeJobs(requests)
            for branch,request,outcome in zip(branches,requests,outcomes):
                branch['project'].state=readWorkState(outcome['work_project']['state'])
                branch['burden']+=outcome['total_burden']/3600
                branch['unfinished']+=outcome['unfinished'];branch['intended']+=outcome['intended']
                branch['jobs'].append(str(Path(request['output']).relative_to(self.output)))
                branch['cycles'].append({'burden_hours':outcome['total_burden']/3600,
                    'completed_work':outcome['work_project']['state']['completed_work'],
                    'unfinished':outcome['unfinished'],'clear_wait_seconds':outcome['work_project']['clear_wait_seconds']})
                if not self.scheduling:branch['cycles'][-1]['extra_cost']=outcome['work_project']['state']['extra_cost']
        for option in options:
            members=[row for row in branches if row['option']==option['id']]
            option['samples']=[{'traffic_hours':row['burden'],'unfinished':row['unfinished'],'intended':row['intended'],
                'finished_at':row['project'].state.finished_at,'remaining_work':max(0,project.model.total_work-row['project'].state.completed_work),
                'jobs':row['jobs'],'cycles':row['cycles']} for row in members]
            keys=['traffic_hours','unfinished','intended','remaining_work']
            if not self.scheduling:
                keys+=['new_cost','total_cost']
                for sample,member in zip(option['samples'],members):
                    sample.update(new_cost=member['project'].state.extra_cost-project.state.extra_cost,
                                  total_cost=member['project'].state.extra_cost)
            option['mean']={key:sum(row[key] for row in option['samples'])/samples for key in keys}
            option['mean']['score']=option['mean']['traffic_hours']
            if not self.scheduling:
                option['mean']['score']+=self.settings['construction']['cost_weight']*option['mean']['new_cost']
            option['feasible']=all(row['remaining_work']<1e-7 and (self.scheduling or row['total_cost']<=self.settings['planning']['budget']+1e-7) for row in option['samples'])
        feasible=[row for row in options if row['feasible']]
        if not feasible:raise ValueError('No feasible proposal completes the common project within the declared constraints')
        recommended=min(feasible,key=lambda row:(row['mean']['score'],row['id']!='hold'))['id']
        jobs={name for row in branches for name in row['jobs']}
        forecast={'review':review_id,'options':options,'recommended':recommended,
            'objective':'remaining traffic vehicle-hours; project completion required',
            'proposal_sha256':sha256(self.output/'llm'/review_id/'proposal.json'),
            'job_hashes':{name:sha256(self.output/name) for name in jobs}}
        if not self.scheduling:
            forecast.update(objective='remaining traffic vehicle-hours plus cost_weight times NEW investment; completion and budget required',
                            cost_weight=self.settings['construction']['cost_weight'])
        selected=requireSelection(self,review_id,json.loads(json.dumps(forecast)))
        if not selected['feasible']:raise ValueError('Chosen plan fails feasibility constraints')
        project.commit(readWorkPlan(selected['plan']))
        return review_id,selected['id']

    def run(self):
        with exclusiveRun(self.output):
            self.verifyFrozen()
            if self.settings['status']!='ready':raise ValueError('Draft construction study cannot run scientifically')
            rows=[]
            for world_index,world in enumerate(read_json(self.output/'worlds.json'),1):
                world_settings=next(row for row in self.settings['worlds'] if row['name']==world['name'])
                self.history=[self.output/'assets'/name for name in world_settings.get('history',self.bundle['history'])]
                projects={method:self.newProject() for method in methods}
                histories={method:[] for method in methods};past_periods=[]
                for stage,relative in enumerate(world['periods'],1):
                    requests=[];records=[]
                    for method,controller in methods.items():
                        project=projects[method];review=None;action='carry'
                        if method in ['long_only','coupled'] and stage in self.settings['planning']['reviews'] and project.state.finished_at is None:
                            review,action=self.review(world_index,stage,controller,project,past_periods,histories[method],len(world['periods'])-stage+1)
                        request=self.workJob(self.output/relative,controller,project,actual=True);requests.append(request)
                        records.append({'period':stage,'decision':review,'action':action,'plan':asdict(project.plan),
                                        'state_before':asdict(project.state),'outcome':str(Path(request['output']).relative_to(self.output))})
                    outcomes=self.executeJobs(requests)
                    for method,record,outcome in zip(methods,records,outcomes):
                        projects[method].state=readWorkState(outcome['work_project']['state'])
                        histories[method].append(record)
                    past_periods.append(self.output/relative)
                    atomic_write_json(self.output/'progress.json',{'world':world['name'],'period':stage,'completed_worlds':rows,'current':histories})
                    print(f'Completed {world["name"]} construction cycle {stage}/{len(world["periods"])}',flush=True)
                for method in methods:
                    outcomes=[read_json(self.output/record['outcome']) for record in histories[method]]
                    state=projects[method].state
                    if state.finished_at is None:raise ValueError(f'{world["name"]}/{method}: project unfinished at common cutoff')
                    rows.append({'world':world['name'],'method':method,'periods':histories[method],
                        'traffic_hours':sum(row['total_burden'] for row in outcomes)/3600,
                        'intended':sum(row['intended'] for row in outcomes),'completed':sum(row['completed'] for row in outcomes),
                        'finished_at':state.finished_at,
                        'collisions':sum(row['collisions'] for row in outcomes),'teleports':sum(row['teleports'] for row in outcomes)})
                    if not self.scheduling:rows[-1]['cost']=state.extra_cost
            atomic_write_json(self.output/'results.json',rows)
            (self.output/'awaiting_llm.json').unlink(missing_ok=True)
            return rows
