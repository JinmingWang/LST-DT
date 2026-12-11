"""Microscopic receding-horizon signal decisions, with exact-state branching."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import multiprocessing
import numpy as np
from lstdt.io import read_json
from .world import SumoWorld, advanceWorld, networkController
from .green import SpeedAdvisor
from .objective import rankMetrics


def contentHash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()


class SimulationDecisionWorld(SumoWorld):
    def __init__(self,folder,protocol,seed,prior_paths,settings):
        self.use_actuated = settings.get('use_actuated', True)
        if type(self.use_actuated) is not bool:raise ValueError('use_actuated must be a boolean')
        super().__init__(folder,networkController('forecast', settings),protocol,seed)
        self.settings=settings
        self.branch_mode=False;self.short_seed=settings["seed"];self.decisions=[]
        self.nominal=self.getPrograms()
        self.speed_advisor = SpeedAdvisor(self.simulator, settings['speed_advice']) if settings.get('speed_advice') else None
        self.routes=read_json(Path(folder)/'routes.json')
        prior=[row for path in prior_paths for row in read_json(path)['requests']]
        self.prior_counts=np.bincount([row['od_index'] for row in prior],minlength=len(self.routes)).astype(float)
        self.prior_rate=len(prior)/(protocol['departure_end']*len(prior_paths))
        self.branch_context=multiprocessing.get_context('fork')

    def close(self):
        super().close()

    def getPrograms(self):
        result={}
        for key in self.signal_ids:
            active_id = self.simulator.trafficlight.getProgram(key)
            logic=next(row for row in self.simulator.trafficlight.getAllProgramLogics(key) if row.programID == active_id)
            result[key]={'program_id':logic.programID,'phases':[{'duration':phase.duration,'state':phase.state} for phase in logic.phases]}
            if self.use_actuated:
                if logic.type != 3:raise ValueError('Forecast requires actuated signal programs')
                result[key]['max_gap'] = float(self.simulator.trafficlight.getParameter(key, 'max-gap') or '3')
        return result

    def applyPrograms(self,programs,clocks):
        for key,logic in programs.items():
            if self.use_actuated:
                # Update a runtime-supported policy parameter, never reset phase clocks or detectors.
                self.simulator.trafficlight.setParameter(key, 'max-gap', str(logic['max_gap']))
                continue
            phase,remaining=clocks[key]
            phases=[self.simulator.trafficlight.Phase(row['duration'],row['state']) for row in logic['phases']]
            logic=self.simulator.trafficlight.Logic(logic['program_id'],0,phase,phases)
            self.simulator.trafficlight.setProgramLogic(key,logic)
            self.simulator.trafficlight.setPhase(key,phase)
            self.simulator.trafficlight.setPhaseDuration(key,remaining)

    def makeCandidates(self,programs):
        if self.use_actuated:
            responsive = deepcopy(self.nominal)
            sustained = deepcopy(self.nominal)
            pressure = deepcopy(self.nominal)
            for key in self.signal_ids:
                responsive[key]['max_gap'] = max(.5, self.nominal[key]['max_gap'] * .5)
                sustained[key]['max_gap'] = self.nominal[key]['max_gap'] * 1.5
                links = self.simulator.trafficlight.getControlledLinks(key)
                state = self.simulator.trafficlight.getRedYellowGreenState(key)
                lanes = {movement[0] for link in links for movement in link}
                served = {movement[0] for index,link in enumerate(links) if state[index] in 'gG' for movement in link}
                queues = {lane:self.simulator.lane.getLastStepHaltingNumber(lane) for lane in lanes}
                share = (1 + sum(queues[lane] for lane in served)) / (2 + sum(queues.values()))
                pressure[key]['max_gap'] = self.nominal[key]['max_gap'] * (.5 + share)
            return {'retain':programs, 'nominal':deepcopy(self.nominal), 'pressure':pressure,
                    'responsive':responsive, 'sustained':sustained}
        pressure=deepcopy(self.nominal)
        for key,logic in pressure.items():
            links=self.simulator.trafficlight.getControlledLinks(key)
            green=[index for index,phase in enumerate(logic['phases']) if any(value in phase['state'] for value in 'Gg') and 'y' not in phase['state']]
            weights=[]
            for index in green:
                lanes={movement[0] for link_index,state in enumerate(logic['phases'][index]['state']) if state in 'Gg' for movement in links[link_index]}
                weights.append(1+sum(self.simulator.lane.getLastStepHaltingNumber(lane) for lane in lanes))
            total=sum(logic['phases'][index]['duration'] for index in green)
            for index,weight in zip(green,weights):logic['phases'][index]['duration']=float(np.clip(total*weight/sum(weights),self.settings['min_green'],self.settings['max_green']))
        return {'retain':programs,'nominal':deepcopy(self.nominal),'pressure':pressure}

    def sampleFuture(self,now,end):
        observed=[row for row in self.requests.values() if row['due']>=max(0,now-self.settings['history_seconds'])]
        counts=np.bincount([row['od_index'] for row in observed],minlength=len(self.routes)).astype(float)
        weights=counts+self.settings['od_prior_strength']*self.prior_counts/self.prior_counts.sum();weights/=weights.sum()
        rate=(len(observed)+self.prior_rate*self.settings['prior_seconds'])/(min(now,self.settings['history_seconds'])+self.settings['prior_seconds'])
        stop=min(end,self.protocol['departure_end'])
        rng=np.random.default_rng(self.short_seed+int(now)*17)
        calendar = self.protocol.get('arrival_calendar')
        if calendar:
            width = self.protocol['departure_end']/len(calendar)
            def exposure(begin, finish):
                return sum(max(0,min(finish,(index+1)*width)-max(begin,index*width))*value
                           for index,value in enumerate(calendar))
            observed_exposure=exposure(max(0,now-self.settings['history_seconds']),min(now,self.protocol['departure_end']))
            rate=(len(observed)+self.prior_rate*self.settings['prior_seconds'])/(observed_exposure+self.settings['prior_seconds'])
            times=[]
            for index,value in enumerate(calendar):
                begin=max(now,index*width);finish=min(stop,(index+1)*width)
                if finish<=begin:continue
                count=int(rng.poisson(rate*(finish-begin)*value))
                times.extend(rng.uniform(begin,finish,count))
            times.sort()
        else:
            count=int(rng.poisson(rate*max(0,stop-now)))
            times=sorted(rng.uniform(now,stop,count)) if count else []
        future=[]
        for index,due in enumerate(times):
            od_index=int(rng.choice(len(self.routes),p=weights))
            future.append({'id':f'pred_{int(now)}_{index}','due':float(due),'od_index':od_index,'route':self.routes[od_index]})
        return future

    def branchSignature(self):
        signature=self.signature()
        if getattr(self,'work_execution',None):signature['work_execution']=self.work_execution.signature()
        if getattr(self,'road_closure',None):signature['road_closure']=self.road_closure.signature()
        inactive=set(self.requests)-set(self.arrivals)-set(signature['vehicles'])
        # Include waiting and teleporting vehicle identities without advancing state.
        # A fork duplicates these objects; it never reloads or re-inserts them.
        signature['pending']={key:list(self.simulator.vehicle.getRoute(key)) for key in sorted(inactive)}
        if self.use_actuated:
            signature['actuated_parameters'] = self.getPrograms()
            signature['spent_duration'] = {key:self.simulator.trafficlight.getSpentDuration(key) for key in self.signal_ids}
            signature['detectors'] = {key:self.simulator.inductionloop.getTimeSinceDetection(key) for key in self.simulator.inductionloop.getIDList()}
        if self.emission_meter:
            signature['emissions'] = self.emission_meter.metrics()
        if self.speed_advisor:
            signature['advice'] = {'mode': self.speed_advisor.mode, 'limits': dict(self.speed_advisor.original_limits), 'active': sorted(self.speed_advisor.active), 'commands': self.speed_advisor.commands}
        return signature

    def decide(self):
        now=float(self.simulator.simulation.getTime());end=min(now+self.settings['horizon'],self.protocol['end'])
        programs=self.getPrograms()
        clocks={key:(self.simulator.trafficlight.getPhase(key),self.simulator.trafficlight.getNextSwitch(key)-now) for key in self.signal_ids}
        before=self.branchSignature();future=self.sampleFuture(now,end);candidates=self.makeCandidates(programs)
        speed_modes = {key: self.speed_advisor.mode if self.speed_advisor else 'off' for key in candidates}
        if self.speed_advisor:
            candidates.update({'cruise': programs, 'arrival': programs, 'pressure_arrival': candidates['pressure'], 'advice_off': programs})
            speed_modes.update(cruise='cruise', arrival='arrival', pressure_arrival='arrival', advice_off='off')
            if self.use_actuated:
                candidates['basic_actuated'] = deepcopy(self.nominal)
                speed_modes['basic_actuated'] = 'off'
        scores={};starts=[];metrics={}
        initial_co2 = self.emission_meter.co2_mg if self.emission_meter else 0
        def simulateBranch(connection,plan,speed_mode):
            try:
                self.branch_mode=True
                initial=contentHash(self.branchSignature())
                if plan!=programs:self.applyPrograms(plan,clocks)
                if self.speed_advisor:self.speed_advisor.mode=speed_mode
                advanceWorld(self,future,end)
                outcome = self.outcomes(begin=now)
                if self.emission_meter:outcome['co2_mg'] -= initial_co2
                connection.send({'score':outcome['total_burden'],'metrics':outcome,'start':initial})
            except Exception as error:connection.send({'error':repr(error)})
            finally:connection.close()
        for name,plan in candidates.items():
            receiver,sender=self.branch_context.Pipe(duplex=False)
            process=self.branch_context.Process(target=simulateBranch,args=(sender,plan,speed_modes[name]))
            process.start();sender.close()
            if not receiver.poll(self.settings['branch_timeout']):
                process.terminate();process.join();raise TimeoutError('Short-term branch timed out')
            result=receiver.recv();receiver.close();process.join()
            if process.exitcode or 'error' in result:raise RuntimeError(result)
            scores[name]=result['score'];starts.append(result['start']);metrics[name]=result['metrics']
        if contentHash(self.branchSignature())!=contentHash(before):raise ValueError('Branch leaked into live world')
        if any(value!=contentHash(before) for value in starts):raise ValueError('Branch starts differ')
        if self.protocol.get('objective', {}).get('kind') == 'carbon':scores=rankMetrics(metrics,self.protocol['objective'])
        action=min(scores,key=lambda key:(scores[key],key!='retain',key))
        if candidates[action]!=programs:self.applyPrograms(candidates[action],clocks)
        if self.speed_advisor:self.speed_advisor.mode=speed_modes[action]
        self.decisions.append({'time':now,'horizon':end-now,'scores':scores,'action':action,'state_hash':starts[0],
            'all_branch_starts_identical':len(set(starts))==1,'future_hash':contentHash(future),'future_count':len(future),
            'past_request_count':len(self.requests),'score':'global incremental requested-vehicle burden','branches':len(scores),
            'isolation':'Linux fork copies the single-threaded live SUMO state; child forecasts never modify the parent.'})
        if self.use_actuated:
            self.decisions[-1].update(use_actuated=True, signal_policy='forecast-selected max-gap with continuous native actuation',
                                    selected_parameters={key:plan['max_gap'] for key,plan in candidates[action].items()})
        if self.emission_meter:
            self.decisions[-1].update(metrics=metrics, speed_modes=speed_modes, speed_mode=speed_modes[action], score='service-constrained CO2' if self.protocol.get('objective', {}).get('kind') == 'carbon' else 'traffic burden')

    def step(self):
        now=self.simulator.simulation.getTime()
        if not self.branch_mode and abs(now/self.settings['interval']-round(now/self.settings['interval']))<1e-7:self.decide()
        if self.speed_advisor:self.speed_advisor.apply()
        super().step()
