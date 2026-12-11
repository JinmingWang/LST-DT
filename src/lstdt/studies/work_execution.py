"""Traffic-coupled construction clock, identical in actual and forked futures.

Unlike the empty-road calendar calculator, this clock waits for the work zone
to clear. It advances only at completed microscopic steps; no vehicle is removed.
"""
from dataclasses import asdict
from copy import deepcopy
import math

from .construction import ConstructionProject, WorkState


class WorkExecution:
    def __init__(self, project, closure, step_length):
        self.project = project
        self.closure = closure
        self.step_length = step_length
        self.time_offset = project.state.time
        self.previous_time = None
        self.previous_phase = 'open'
        self.previous_night = False
        self.previous_window = None
        self.closed = False
        self.finish_work_at = None
        self.clear_wait_seconds = 0.
        self.trace = []
        self.phase = 'open'
        model = project.model
        for value in [model.cycle_seconds,model.setup_seconds,model.clearance_seconds]:
            if not math.isclose(value/step_length,round(value/step_length)):
                raise ValueError('Construction times must align with simulation steps')

    def occupied(self):
        return any(self.closure.simulator.edge.getLastStepVehicleNumber(edge_id)>0 for edge_id in self.closure.edges)

    def advanceTo(self, now):
        simulation_time = now
        now += self.time_offset
        model = self.project.model; state = self.project.state
        if self.previous_time is not None:
            delta = now-self.previous_time
            if delta < -1e-8 or delta > self.step_length+1e-7:
                raise ValueError('Construction must follow every microscopic step')
            # Permissions and detours were applied before the previous step.
            # Work is credited only for a productive interval with a clear zone
            # at both sampled ends. Waiting remains charged as occupied site time.
            if self.previous_phase != 'open' and isinstance(state, WorkState):
                rate = ((self.project.plan.crews-1)*model.extra_crew_cost_per_hour
                        +(self.project.plan.crews*model.night_cost_per_crew_hour if self.previous_night else 0))
                state.extra_cost += delta/3600*rate
            if self.previous_phase == 'work' and not self.occupied():
                rate = model.base_rate_per_hour*self.project.plan.crews**model.crew_exponent
                if self.previous_night:rate *= model.night_productivity
                state.completed_work = min(model.total_work,state.completed_work+delta/3600*rate)
                if state.completed_work >= model.total_work-1e-9 and self.finish_work_at is None:
                    state.completed_work = model.total_work;self.finish_work_at = now
            elif self.previous_phase == 'waiting':self.clear_wait_seconds += delta
        state.time = now
        offset = now%model.cycle_seconds
        window = next(((start,end,night) for start,end,night in self.project.plan.windows if start<=offset<end),None)
        phase = 'open'
        night = False
        if self.finish_work_at is not None and state.finished_at is None:
            if now >= self.finish_work_at+model.clearance_seconds-1e-7:
                state.finished_at = now
        if state.finished_at is None and window is not None:
            start,end,night = window
            if self.finish_work_at is not None:phase = 'clearance'
            elif offset < start+model.setup_seconds:phase = 'setup'
            elif offset >= end-model.clearance_seconds:phase = 'clearance'
            elif self.occupied():phase = 'waiting'
            else:phase = 'work'
        self.closed = phase != 'open'
        self.closure.beforeAdvance(simulation_time,self.closed)
        if phase != self.phase:
            entry = {'time':now,'phase':phase,'completed_work':state.completed_work,
                     'occupied':self.occupied()}
            if isinstance(state, WorkState):entry['extra_cost'] = state.extra_cost
            self.trace.append(entry)
        self.phase = phase; self.previous_phase = phase
        self.previous_night = night;self.previous_window = window;self.previous_time = now

    def commit(self, plan):
        if self.closed:raise ValueError('Cannot change resources before the site clears')
        return self.project.commit(plan)

    def signature(self):
        return {'state':asdict(self.project.state),'plan':asdict(self.project.plan),
                'previous_time':self.previous_time,'previous_phase':self.previous_phase,
                'previous_night':self.previous_night,'previous_window':self.previous_window,
                'finished_work_at':self.finish_work_at,'clear_wait_seconds':self.clear_wait_seconds,
                'closed':self.closed,'phase':self.phase,'trace':deepcopy(self.trace)}
