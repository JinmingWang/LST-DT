"""Strict, small configuration contract for period-based five-group studies."""
from dataclasses import dataclass
import math
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as element_tree

from lstdt.io import read_json

methods = {'fixed': 'fixed', 'native': 'native', 'short_only': 'forecast',
           'long_only': 'fixed', 'coupled': 'forecast'}


def checkKeys(value, required, optional=()):
    missing = set(required) - value.keys()
    unknown = value.keys() - set(required) - set(optional)
    if missing or unknown:
        raise ValueError(f'Missing settings {sorted(missing)}; unknown settings {sorted(unknown)}')


def positive(value, name, zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0 or (not zero and value == 0):
        raise ValueError(f'{name} must be finite and {"nonnegative" if zero else "positive"}')


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z][a-z0-9_]*', value):
        raise ValueError(f'Unsafe identifier: {value!r}')


@dataclass(frozen=True)
class StudySpec:
    data: dict
    project_root: Path
    asset_dir: Path

    @classmethod
    def load(cls, path, project_root):
        data = read_json(Path(path))
        root_dir = Path(project_root).resolve()
        asset_dir = (root_dir / data['asset_dir']).resolve()
        result = cls(data, root_dir, asset_dir)
        result.validate()
        return result

    def validate(self):
        data = self.data
        checkKeys(data, ['version', 'name', 'status', 'asset_dir', 'simulation', 'short_term',
                         'forecast', 'planning', 'profiles', 'worlds', 'execution'], ['objective','construction'])
        if data['version'] != 1 or data['status'] not in ['ready', 'draft']:
            raise ValueError('Unsupported version or status')
        identifier(data['name'])
        sim = data['simulation']
        checkKeys(sim, ['end', 'departure_end', 'step_length', 'trace_interval'])
        for key, value in sim.items(): positive(value, key)
        if sim['end'] <= sim['departure_end']:
            raise ValueError('A drain window after demand is required')
        short = data['short_term']
        checkKeys(short, ['interval', 'horizon', 'history_seconds', 'prior_seconds',
                          'od_prior_strength', 'min_green', 'max_green', 'seed', 'branch_timeout'], ['speed_advice', 'use_actuated'])
        for key, value in short.items():
            if key not in ['speed_advice', 'use_actuated']:positive(value, key)
        if type(short.get('use_actuated', True)) is not bool:raise ValueError('use_actuated must be a boolean')
        if 'objective' in data:
            objective = data['objective']
            if objective.get('kind') == 'traffic':checkKeys(objective, ['kind'])
            elif objective.get('kind') == 'carbon':
                checkKeys(objective, ['kind', 'burden_tolerance', 'burden_allowance_seconds', 'unfinished_allowance'])
                for key, value in objective.items():
                    if key != 'kind':positive(value, key, zero=True)
            else:raise ValueError('Unknown objective')
        if 'speed_advice' in short:
            advice = short['speed_advice']
            checkKeys(advice, ['edges', 'cruise_speed', 'min_speed', 'compliance', 'seed', 'stop_buffer', 'arrival_buffer'])
            if not advice['edges'] or len(set(advice['edges'])) != len(advice['edges']):raise ValueError('Unique corridor edges required')
            for key, value in advice.items():
                if key != 'edges':positive(value, key, zero=key == 'compliance')
            if advice['compliance'] > 1 or advice['min_speed'] > advice['cruise_speed']:raise ValueError('Invalid speed advice bounds')
        if short['min_green'] > short['max_green']:
            raise ValueError('Green duration bounds reversed')
        for value in [sim['end'], sim['departure_end'], sim['trace_interval'], short['interval'], short['horizon']]:
            if not math.isclose(value / sim['step_length'], round(value / sim['step_length'])):
                raise ValueError('Times must align with simulation step_length')
        forecast = data['forecast']
        checkKeys(forecast, ['samples', 'seed', 'history_periods'])
        for key, value in forecast.items():
            if type(value) is not int or value < (0 if key == 'history_periods' else 1):
                raise ValueError(f'Invalid forecast {key}')
        execution = data['execution']
        checkKeys(execution, ['workers', 'worker_timeout', 'python'])
        if type(execution['workers']) is not int or not 1 <= execution['workers'] <= 8:
            raise ValueError('workers must be between 1 and 8')
        positive(execution['worker_timeout'], 'worker_timeout')
        if not Path(execution['python'] or sys.executable).is_file():
            raise ValueError('Worker Python does not exist')
        bundle = read_json(self.asset_dir / 'bundle.json')
        networks = bundle['networks']
        catalog = read_json(self.asset_dir / 'catalog.json')
        if not catalog or not bundle['history']:
            raise ValueError('OD catalog and historical prior periods are required')
        geometry_signatures = {}
        for name, network in networks.items():
            identifier(name)
            folder = self.assetPath(network['folder'])
            routes = read_json(folder / 'routes.json')
            if len(routes) != len(catalog): raise ValueError('OD coverage differs')
            for controller in ['fixed', 'adaptive']:
                tree = element_tree.parse(folder / f'{controller}.net.xml').getroot()
                geometry = tuple(sorted((edge.get('id'), tuple((lane.get('id'), lane.get('shape'), lane.get('width')) for lane in edge.findall('lane'))) for edge in tree.findall('edge') if not edge.get('id').startswith(':')))
                geometry_id = network['geometry_id']
                if geometry_id in geometry_signatures and geometry_signatures[geometry_id] != geometry:
                    raise ValueError('Different road geometry shares a geometry_id')
                geometry_signatures[geometry_id] = geometry
                edges = {edge.get('id') for edge in tree.findall('edge')}
                connections = {(row.get('from'), row.get('to')) for row in tree.findall('connection')}
                for route, od in zip(routes, catalog):
                    if not route or route[0] != od['origin'] or route[-1] != od['destination']:
                        raise ValueError('Route endpoints differ from catalog')
                    if not set(route) <= edges or any(pair not in connections for pair in zip(route, route[1:])):
                        raise ValueError('Route uses missing road or connection')
            if not (folder / 'types.rou.xml').is_file(): raise ValueError('Vehicle types missing')
            if short.get('speed_advice') and not set(short['speed_advice']['edges']) <= edges:
                raise ValueError('Corridor edge missing in a candidate network')
            if data.get('objective', {}).get('kind') == 'carbon' or short.get('speed_advice'):
                vehicle = element_tree.parse(folder / 'types.rou.xml').find("vType[@id='car']")
                if vehicle is None or not vehicle.get('emissionClass'):raise ValueError('Explicit emissionClass required')
        for path in bundle['history']:
            self.validatePeriod(read_json(self.assetPath(path)), len(catalog))
        for name, profile in data['profiles'].items():
            identifier(name)
            checkKeys(profile, ['weights', 'rate_multiplier'], ['shape'])
            if 'shape' in profile:
                profile_shape = read_json(self.assetPath(profile['shape']))
                for value in profile_shape:positive(value,'profile shape',zero=True)
                if not profile_shape or not math.isclose(sum(profile_shape),1):raise ValueError('Profile shape must sum to one')
            weights = read_json(self.assetPath(profile['weights']))
            if len(weights) != len(catalog): raise ValueError('Profile OD count differs')
            for value in weights: positive(value, 'OD weight', zero=True)
            if sum(weights) <= 0: raise ValueError('Empty demand profile')
            positive(profile['rate_multiplier'], 'rate_multiplier')
        shape = read_json(self.asset_dir / 'shape.json')
        for value in shape: positive(value, 'arrival shape', zero=True)
        if not shape or not math.isclose(sum(shape), 1): raise ValueError('Arrival shape must sum to one')
        if not data['worlds']: raise ValueError('No worlds')
        names = []
        lengths = []
        for world in data['worlds']:
            checkKeys(world, ['name', 'seed', 'rate', 'periods'],['history'])
            if 'history' in world:
                if not world['history']:raise ValueError('World-specific history cannot be empty')
                for path in world['history']:self.assetPath(path)
            identifier(world['name']); names.append(world['name'])
            positive(world['rate'], 'world rate')
            if type(world['seed']) is not int or world['seed'] < 1: raise ValueError('Explicit positive seeds required')
            if not world['periods'] or any(name not in data['profiles'] for name in world['periods']):
                raise ValueError('Unknown or missing period demand profile')
            lengths.append(len(world['periods']))
        if len(set(names)) != len(names) or len(set(lengths)) != 1:
            raise ValueError('World names must be unique and period counts matched')
        plan = data['planning']
        scheduling = data.get('construction', {}).get('mode') == 'scheduling'
        checkKeys(plan, ['initial_state', 'reviews', 'actions'] + ([] if scheduling else ['budget']), ['mode', 'baseline_design'])
        if scheduling and 'baseline_design' in plan:raise ValueError('Scheduling has no financial baseline design')
        if plan.get('mode', 'automatic') not in ['automatic', 'llm_review']:raise ValueError('Unknown planning mode')
        if plan.get('mode') == 'llm_review' and plan['actions']:raise ValueError('LLM review requires fresh proposals, not a standing action menu')
        if 'baseline_design' in plan:
            checkKeys(plan['baseline_design'], ['description', 'shared_sunk_cost'])
            positive(plan['baseline_design']['shared_sunk_cost'], 'shared baseline cost', zero=True)
        if plan['initial_state'] not in networks: raise ValueError('Unknown initial state')
        if not scheduling:positive(plan['budget'], 'budget', zero=True)
        reviews = plan['reviews']
        if not reviews or reviews != sorted(set(reviews)) or any(type(x) is not int or not 1 <= x <= lengths[0] for x in reviews):
            raise ValueError('Reviews are unique one-based period indices')
        action_names = []
        for action in plan['actions']:
            checkKeys(action, ['id', 'from', 'to', 'cost', 'construction_periods', 'affected_edges', 'speed_factor'])
            identifier(action['id']); action_names.append(action['id'])
            if action['id'] == 'hold' or not action['from'] or not set(action['from']) <= networks.keys() or action['to'] not in networks:
                raise ValueError('Invalid action states or reserved hold name')
            positive(action['cost'], 'cost', zero=True)
            if type(action['construction_periods']) is not int or action['construction_periods'] < 0:
                raise ValueError('Construction periods must be nonnegative integers')
            positive(action['speed_factor'], 'speed_factor')
            if action['speed_factor'] > 1: raise ValueError('Construction speed factor cannot increase capacity')
            for state in action['from']:
                tree = element_tree.parse(self.assetPath(networks[state]['folder']) / 'fixed.net.xml')
                edges = {row.get('id') for row in tree.findall('edge')}
                if not set(action['affected_edges']) <= edges: raise ValueError('Construction road missing')
        if len(set(action_names)) != len(action_names): raise ValueError('Duplicate actions')
        if 'construction' in data:
            from .construction import readWorkModel,WorkPlan,ConstructionProject, SchedulingModel
            work = data['construction']
            checkKeys(work,['model','normal_plan','closed_edges'] + (['mode'] if scheduling else ['cost_weight','common_cost']))
            model = readWorkModel(work['model'])
            if isinstance(model, SchedulingModel) != scheduling:raise ValueError('Construction mode and model disagree')
            normal = WorkPlan(work['normal_plan']['crews'],tuple(tuple(row) for row in work['normal_plan']['windows']))
            ConstructionProject(model,normal)
            if model.cycle_seconds != sim['end']:raise ValueError('One simulated operating cycle must match the construction clock')
            if not scheduling:
                positive(work['cost_weight'],'cost weight');positive(work['common_cost'],'common cost',zero=True)
            if plan.get('mode') != 'llm_review':raise ValueError('Resource planning requires session LLM review')
            folder = self.assetPath(networks[plan['initial_state']]['folder'])
            from .routing import RoadRouter
            audit = RoadRouter(folder/'fixed.net.xml').auditClosure(read_json(folder/'routes.json'),work['closed_edges'])
            if not audit['affected_od_count'] or audit['unreachable_od_indices']:
                raise ValueError('Work zone must affect routes and retain all OD access')

    def assetPath(self, value):
        path = (self.asset_dir / value).resolve()
        if not path.is_relative_to(self.asset_dir) or not path.is_file() and not path.is_dir():
            raise ValueError(f'Missing or out-of-bundle input: {value}')
        return path

    def validatePeriod(self, period, od_count):
        previous = -1
        ids = set()
        for row in period['requests']:
            if not previous <= row['due'] < self.data['simulation']['departure_end'] or row['due'] < 0:
                raise ValueError('Requests must be ordered and within departure window')
            if row['id'] in ids or type(row['od_index']) is not int or not 0 <= row['od_index'] < od_count:
                raise ValueError('Duplicate vehicle or invalid OD')
            previous = row['due']; ids.add(row['id'])
