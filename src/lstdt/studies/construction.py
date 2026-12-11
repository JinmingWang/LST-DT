"""Deterministic resource/work calendar shared by actual and forecast worlds.

Time is seconds, productivity is work units per hour, and charges are relative
investment units. This module does not propose or select a construction plan.
Traffic effects must be evaluated separately on the generated closure timeline.
"""
from copy import deepcopy
from dataclasses import dataclass, field
import math


def finiteNumber(value, name, minimum=0, strict=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'{name} must be finite numeric')
    if value < minimum or (strict and value == minimum):
        raise ValueError(f'{name} outside allowed range')


@dataclass(frozen=True)
class WorkModel:
    total_work: float
    cycle_seconds: float
    base_rate_per_hour: float
    crew_exponent: float
    max_crews: int
    setup_seconds: float
    clearance_seconds: float
    extra_crew_cost_per_hour: float
    night_cost_per_crew_hour: float
    mobilization_cost_per_crew: float
    schedule_change_cost: float
    night_productivity: float
    night_windows: tuple
    permitted_windows: tuple | None = None

    def __post_init__(self):
        for name in self.__dataclass_fields__:
            if name not in ['night_windows','permitted_windows']:finiteNumber(getattr(self, name), name)
        for name in ['total_work', 'cycle_seconds', 'base_rate_per_hour', 'crew_exponent', 'night_productivity']:
            finiteNumber(getattr(self, name), name, strict=True)
        if self.crew_exponent > 1 or self.night_productivity > 1:
            raise ValueError('Diminishing crew returns and night productivity must be <= 1')
        if type(self.max_crews) is not int or self.max_crews < 1:
            raise ValueError('max_crews must be a positive integer')
        previous_end = 0
        for start,end in self.night_windows:
            finiteNumber(start,'night start');finiteNumber(end,'night end')
            if start < previous_end or end <= start or end > self.cycle_seconds:
                raise ValueError('Invalid public night calendar')
            previous_end = end
        if self.permitted_windows is not None:
            if not self.permitted_windows:raise ValueError('No permitted working windows')
            previous_end = 0
            for start,end in self.permitted_windows:
                finiteNumber(start,'permit start');finiteNumber(end,'permit end')
                if start < previous_end or end <= start or end > self.cycle_seconds:
                    raise ValueError('Invalid work permits')
                previous_end = end


@dataclass(frozen=True)
class SchedulingModel:
    """Physical construction assumptions for fixed-resource scheduling."""
    total_work: float
    cycle_seconds: float
    base_rate_per_hour: float
    setup_seconds: float
    clearance_seconds: float
    night_productivity: float
    night_windows: tuple
    permitted_windows: tuple
    fixed_crews: int = 1
    max_window_seconds: float = 900

    @property
    def max_crews(self):
        return self.fixed_crews

    @property
    def crew_exponent(self):
        return 1.

    def __post_init__(self):
        if type(self.fixed_crews) is not int or self.fixed_crews != 1:
            raise ValueError('Scheduling comparison requires one fixed crew package')
        finiteNumber(self.max_window_seconds, 'available window time', strict=True)
        if self.max_window_seconds > self.cycle_seconds:
            raise ValueError('Available window time exceeds a cycle')
        WorkModel(self.total_work, self.cycle_seconds, self.base_rate_per_hour, 1.,
                  self.fixed_crews, self.setup_seconds, self.clearance_seconds,
                  0., 0., 0., 0., self.night_productivity, self.night_windows,
                  self.permitted_windows)


def readWorkModel(value):
    return SchedulingModel(**value) if 'fixed_crews' in value else WorkModel(**value)


@dataclass(frozen=True)
class WorkPlan:
    """Explicit LLM-authored resource level and recurring work windows.

    Windows contain (start, end, night) within one cycle; every work window
    includes setup and clearance. Night is a declared calendar property, not
    inferred from low demand. Validation checks it against the public calendar.
    """
    crews: int
    windows: tuple

    def validate(self, model):
        if type(self.crews) is not int or not 1 <= self.crews <= model.max_crews:
            raise ValueError('Resource level exceeds declared bounds')
        if isinstance(model, SchedulingModel):
            if self.crews != model.fixed_crews:
                raise ValueError('Crew capacity is fixed for scheduling')
            if sum(end-start for start,end,_ in self.windows) > model.max_window_seconds + 1e-7:
                raise ValueError('Work windows exceed common crew availability')
        previous_end = 0
        if not self.windows:raise ValueError('At least one work window required')
        for start, end, night in self.windows:
            finiteNumber(start, 'window start'); finiteNumber(end, 'window end')
            if type(night) is not bool or start < previous_end or end > model.cycle_seconds:
                raise ValueError('Unordered, overlapping or out-of-cycle window')
            if end - start <= model.setup_seconds + model.clearance_seconds:
                raise ValueError('Window leaves no productive working time')
            if model.permitted_windows is not None and not any(left<=start and end<=right for left,right in model.permitted_windows):
                raise ValueError('Work extends outside approved construction permits')
            night_seconds = sum(max(0,min(end,night_end)-max(start,night_start))
                                for night_start,night_end in model.night_windows)
            if not math.isclose(night_seconds,end-start if night else 0,abs_tol=1e-7):
                raise ValueError('Work window night flag disagrees with public calendar; split crossing windows')
            previous_end = end


@dataclass
class SchedulingState:
    time: float = 0
    completed_work: float = 0
    finished_at: float | None = None
    events: list = field(default_factory=list)


def readWorkState(value):
    return WorkState(**value) if 'extra_cost' in value else SchedulingState(**value)


@dataclass
class WorkState:
    time: float = 0
    completed_work: float = 0
    extra_cost: float = 0
    finished_at: float | None = None
    events: list = field(default_factory=list)


class ConstructionProject:
    def __init__(self, model, normal_plan):
        normal_plan.validate(model)
        if normal_plan.crews != 1:raise ValueError('Common normal plan uses one resource package')
        if any(night for _,_,night in normal_plan.windows):
            raise ValueError('Common normal plan is daytime construction without night premiums')
        self.model = model
        self.normal_plan = normal_plan
        self.plan = normal_plan
        self.state = SchedulingState() if isinstance(model, SchedulingModel) else WorkState()

    def copy(self):
        return deepcopy(self)

    def commit(self, plan):
        """Change future resources at a cleared cycle boundary, never reset work."""
        plan.validate(self.model)
        if not math.isclose(self.state.time % self.model.cycle_seconds, 0, abs_tol=1e-7):
            raise ValueError('Plan changes require a cleared cycle boundary')
        if self.state.finished_at is not None:raise ValueError('Completed project cannot be rescheduled')
        if plan == self.plan:return 0.
        if isinstance(self.model, SchedulingModel):
            self.state.events.append({'time':self.state.time, 'kind':'commit',
                                      'crews':plan.crews, 'windows':plan.windows})
            self.plan = plan
            return 0.
        cost = max(0, plan.crews - self.plan.crews) * self.model.mobilization_cost_per_crew
        if plan.windows != self.plan.windows:cost += self.model.schedule_change_cost
        self.state.extra_cost += cost
        self.state.events.append({'time':self.state.time, 'kind':'commit', 'crews':plan.crews,
                                  'windows':plan.windows, 'charge':cost})
        self.plan = plan
        return cost

    def advanceCycle(self):
        """Return exact closure/work/cost segments for one complete cycle.

        Windows reopen after clearance, including early completion. Productive
        work stops early enough to clear before each permitted window ends.
        Costs are incremental to the common lump-sum normal construction fee.
        A resource package includes its workers and equipment; its surcharge
        accrues for setup, productive work and clearance, not inactive time.
        """
        model = self.model; state = self.state
        cycle_start = state.time
        if not math.isclose(cycle_start % model.cycle_seconds, 0, abs_tol=1e-7):
            raise ValueError('Cycle must start at a boundary')
        segments = []
        if state.finished_at is None:
            for start, end, night in self.plan.windows:
                remaining = model.total_work - state.completed_work
                if remaining <= 1e-9:break
                rate = model.base_rate_per_hour * self.plan.crews ** model.crew_exponent
                if night:rate *= model.night_productivity
                available = end - start - model.setup_seconds - model.clearance_seconds
                productive_seconds = min(available, remaining / rate * 3600)
                work = min(remaining, productive_seconds * rate / 3600)
                opened_at = cycle_start + start + model.setup_seconds + productive_seconds + model.clearance_seconds
                charge_rate = (0. if isinstance(model, SchedulingModel) else
                               ((self.plan.crews - 1) * model.extra_crew_cost_per_hour
                               + (self.plan.crews * model.night_cost_per_crew_hour if night else 0)))
                charge = (opened_at - cycle_start - start) / 3600 * charge_rate
                state.completed_work += work
                if isinstance(state, WorkState):state.extra_cost += charge
                segment = {'closed_from':cycle_start+start, 'work_from':cycle_start+start+model.setup_seconds,
                           'work_until':opened_at-model.clearance_seconds, 'open_from':opened_at,
                           'work':work, 'completed_work':state.completed_work,
                           'crews':self.plan.crews, 'night':night}
                if isinstance(state, WorkState):
                    segment.update(charge=charge, cumulative_extra_cost=state.extra_cost)
                segments.append(segment)
                if state.completed_work >= model.total_work - 1e-9:
                    state.completed_work = model.total_work
                    state.finished_at = opened_at
                    break
        state.time += model.cycle_seconds
        event = {'time':state.time, 'kind':'cycle', 'segments':deepcopy(segments),
                 'completed_work':state.completed_work}
        if isinstance(state, WorkState):event['extra_cost'] = state.extra_cost
        state.events.append(event)
        return segments

    def forecast(self, cycles):
        if type(cycles) is not int or cycles < 1:raise ValueError('Positive cycle horizon required')
        branch = self.copy()
        segments = [segment for _ in range(cycles) for segment in branch.advanceCycle()]
        return branch.state, segments
