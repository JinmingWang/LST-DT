"""Prepare -> predict -> select -> simulate -> observe -> record; all cases share this flow."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import numpy as np
from lstdt.io import atomic_write_json, read_json, sha256
from .demand import fitObserved, observedPaths, sampleFutures, samplePeriod
from .planning import PlanningState, candidateOptions, scoreOption, selectOption
from .spec import StudySpec, methods
from .objective import rankMetrics, meanMetrics
from .llm import requireProposal, requireSelection, verifySubmissions


def contentHash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def sourceHashes():
    package_dir = Path(__file__).parent
    return {str(path): sha256(path) for path in sorted(package_dir.glob('*.py')) + [package_dir.parent / 'io.py']}


@contextmanager
def exclusiveRun(output):
    with (output / '.lock').open('w') as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('Another process is using this study output') from error
        try: yield
        finally: fcntl.flock(lock_file, fcntl.LOCK_UN)


class StudyRunner:
    def __init__(self, spec, output):
        self.spec = spec
        self.output = Path(output).resolve()
        if self.output.is_relative_to(spec.project_root):
            raise ValueError('Study outputs must be outside the source workspace')

    def prepare(self):
        if self.output.exists() and any(self.output.iterdir()):
            raise ValueError('Output exists; use run/status to resume, or choose a fresh output')
        self.output.mkdir(parents=True, exist_ok=True)
        config = deepcopy(self.spec.data)
        shutil.copytree(self.spec.asset_dir, self.output / 'assets')
        config['asset_dir'] = 'assets'
        atomic_write_json(self.output / 'settings.json', config)
        bundle = read_json(self.output / 'assets/bundle.json')
        shape = read_json(self.output / 'assets/shape.json')
        worlds = []
        for world in config['worlds']:
            rng = np.random.default_rng(world['seed'])
            paths = []
            for index, profile_name in enumerate(world['periods'], 1):
                profile = config['profiles'][profile_name]
                period_shape = read_json(self.output/'assets'/profile['shape']) if 'shape' in profile else shape
                weights = read_json(self.output / 'assets' / profile['weights'])
                period = samplePeriod(int(rng.integers(10000000, 90000000)), weights,
                                      world['rate'] * profile['rate_multiplier'] * config['simulation']['departure_end'] / 3600, period_shape, config['simulation']['departure_end'])
                path = Path('periods') / world['name'] / f'p{index}.json'
                atomic_write_json(self.output / path, period); paths.append(str(path))
            worlds.append({'name': world['name'], 'periods': paths})
        atomic_write_json(self.output / 'worlds.json', worlds)
        files = [path for path in self.output.rglob('*') if path.is_file()]
        manifest = {'config_hash': contentHash(self.spec.data), 'source_hashes': sourceHashes(),
                    'input_hashes': {str(path.relative_to(self.output)): sha256(path) for path in files},
                    'sumo_version': subprocess.check_output(['sumo', '--version'], text=True).splitlines()[0],
                    'worlds': len(worlds), 'groups': list(methods), 'status': 'prepared'}
        atomic_write_json(self.output / 'manifest.json', manifest)
        return manifest

    def verifyFrozen(self):
        manifest = read_json(self.output / 'manifest.json')
        if manifest['config_hash'] != contentHash(self.spec.data):
            raise ValueError('Configuration changed; use a new output directory')
        if manifest['source_hashes'] != sourceHashes():
            raise ValueError('Study implementation changed; do not reuse cached scientific outputs')
        for relative, expected in manifest['input_hashes'].items():
            if sha256(self.output / relative) != expected: raise ValueError(f'Frozen input changed: {relative}')
        if subprocess.check_output(['sumo', '--version'], text=True).splitlines()[0] != manifest['sumo_version']:
            raise ValueError('SUMO version changed')
        self.settings = read_json(self.output / 'settings.json')
        self.bundle = read_json(self.output / 'assets/bundle.json')
        verifySubmissions(self)
        self.protocol = read_json(self.output / 'assets/protocol.json')
        self.history = [self.output / 'assets' / value for value in self.bundle['history']]
        return manifest

    def job(self, period, state, controller, construction=None, actual=False, end=None):
        folder = self.output / 'assets' / self.bundle['networks'][state]['folder']
        request = {'network': str(folder), 'controller': controller, 'period': str(period),
                   'history': [str(path) for path in self.history], 'protocol': self.protocol,
                   'simulation': self.settings['simulation'], 'short_term': self.settings['short_term'],
                   'construction': construction, 'actual': actual, 'end': end,
                   'objective': self.settings.get('objective', {'kind': 'traffic'})}
        identity = {key: value for key, value in request.items() if key != 'period'}
        request['fingerprint'] = contentHash({**identity, 'period_hash': sha256(period),
                                             'sources': sourceHashes(),
                                             'inputs': read_json(self.output / 'manifest.json')['input_hashes'],
                                             'network_assets': {path.name: sha256(path) for path in sorted(folder.iterdir()) if path.is_file()}})
        request['output'] = str(self.output / 'jobs' / (request['fingerprint'] + '.json'))
        return request

    def executeJobs(self, requests):
        unique = {request['fingerprint']: request for request in requests}
        def launch(request):
            path = Path(request['output'])
            checksum_path = path.with_suffix('.sha256')
            if path.exists():
                if not checksum_path.exists() or checksum_path.read_text().strip() != sha256(path):
                    raise ValueError(f'Cached output checksum failed: {path}')
                result = read_json(path)
                if result['fingerprint'] != request['fingerprint']: raise ValueError('Cache identity mismatch')
                return
            request_path = self.output / 'requests' / (request['fingerprint'] + '.json')
            atomic_write_json(request_path, request)
            env = dict(os.environ)
            src_dir = str(Path(__file__).resolve().parents[2])
            env['PYTHONPATH'] = src_dir + os.pathsep + env.get('PYTHONPATH', '')
            process = subprocess.run([self.settings['execution']['python'] or sys.executable,
                                      '-m', 'lstdt.studies.worker', str(request_path)],
                                     capture_output=True, text=True, env=env,
                                     timeout=self.settings['execution']['worker_timeout'])
            if process.returncode:
                request_path.with_suffix('.log').write_text(process.stdout + process.stderr)
                raise RuntimeError(f'Simulation failed; see {request_path.with_suffix(".log")}: {process.stderr[-3000:]}')
            checksum_path.write_text(sha256(path) + '\n')
        with ThreadPoolExecutor(max_workers=self.settings['execution']['workers']) as executor:
            list(executor.map(launch, unique.values()))
        return [read_json(Path(request['output'])) for request in requests]

    def forecast(self, world_index, stage, state, spent, remaining, past_periods, controller, past_outcomes=None):
        sources = observedPaths(self.history, past_periods, self.settings['forecast']['history_periods'])
        model = fitObserved(sources, len(read_json(self.output / 'assets/catalog.json')),
                            self.settings['simulation']['departure_end'], len(read_json(self.output / 'assets/shape.json')))
        seed = self.settings['forecast']['seed'] + (world_index * 1000 + stage if past_periods else 0)
        periods = sampleFutures(model, seed, self.settings['forecast']['samples'], self.settings['simulation']['departure_end'])
        prefix = f'w{world_index}_p{stage}_{controller}'
        paths = []
        for index, period in enumerate(periods):
            path = self.output / 'forecasts' / f'{prefix}_{index}.json'
            atomic_write_json(path, period); paths.append(path)
        planning = dict(self.settings['planning'])
        if planning.get('mode') == 'llm_review':
            if past_outcomes:
                evidence_paths = [self.output / row['outcome'] for row in past_outcomes]
            else:
                evidence_jobs = [self.job(path, self.settings['planning']['initial_state'], 'fixed', actual=True) for path in self.history]
                self.executeJobs(evidence_jobs)
                evidence_paths = [Path(job['output']) for job in evidence_jobs]
            packet = {'review': prefix, 'state': state, 'spent': spent, 'remaining': remaining,
                      'controller': controller, 'budget': planning['budget'],
                      'baseline_design': planning.get('baseline_design'),
                      'observations': [{'path': str(path.relative_to(self.output)), 'sha256': sha256(path)} for path in sources],
                      'operating_evidence': [{'path': str(path.relative_to(self.output)), 'sha256': sha256(path),
                                             'metrics': {key: value for key, value in read_json(path).items() if key not in ['trips', 'short_decisions', 'trace', 'emission_trace']}} for path in evidence_paths],
                      'past_construction': past_outcomes or [], 'networks': self.bundle['networks'],
                      'scope': 'Only historical and completed periods; no actual future requests or outcomes.'}
            # Network inventory is fixed per review, even after this/other reviews add designs.
            packet['networks'] = {key:value for key,value in self.bundle['networks'].items() if key == state or key == planning['initial_state']}
            proposal = requireProposal(self, prefix, packet)
            planning['actions'] = proposal['actions']
        options = candidateOptions(planning, state, spent, remaining)
        requests = []
        for option in options:
            for path in paths:
                requests.append(self.job(path, option['to'], controller))
                if option['construction_periods']: requests.append(self.job(path, state, controller, option))
        results = self.executeJobs(requests)
        result_iter = iter(results)
        for option in options:
            scores = []
            for _ in paths:
                post_result = next(result_iter)
                works_result = next(result_iter) if option['construction_periods'] else post_result
                scores.append(scoreOption(option, post_result['burden'], works_result['burden'], remaining))
                if self.settings.get('objective', {}).get('kind') == 'carbon':
                    option.setdefault('forecast_metrics', []).append({key:scoreOption(option, post_result[key], works_result[key], remaining)
                        for key in ['burden', 'unfinished', 'intended', 'co2_mg']})
            option['scores'] = scores; option['mean'] = sum(scores) / len(scores)
            if 'forecast_metrics' in option:option['metrics'] = meanMetrics(option['forecast_metrics'])
        if self.settings.get('objective', {}).get('kind') == 'carbon':
            ranks = rankMetrics({row['id']:row['metrics'] for row in options}, self.settings['objective'])
            for option in options:option['rank'] = ranks[option['id']]
        chosen = min(options, key=lambda row:(row.get('rank', row['mean']), row['id'] != 'hold', row['cost']))
        if planning.get('mode') == 'llm_review':
            chosen = requireSelection(self, prefix, {'review':prefix, 'options':options, 'recommended':chosen['id'],
                'objective':self.settings.get('objective'), 'proposal_sha256':sha256(self.output / 'llm' / prefix / 'proposal.json'),
                'job_hashes':{str(Path(request['output']).relative_to(self.output)):sha256(Path(request['output'])) for request in requests}})
        record = {'id': prefix, 'state': state, 'spent': spent, 'remaining': remaining, 'controller': controller,
                  'observations': [str(path.relative_to(self.output)) for path in sources],
                  'model': model, 'options': options, 'selected': chosen['id'], 'planning_mode':planning.get('mode', 'automatic'),
                  'jobs': [str(Path(request['output']).relative_to(self.output)) for request in requests]}
        atomic_write_json(self.output / 'decisions' / f'{prefix}.json', record)
        return chosen, prefix

    def smoke(self, seconds=600):
        with exclusiveRun(self.output):
            self.verifyFrozen()
            period = self.output / read_json(self.output / 'worlds.json')[0]['periods'][0]
            end = min(seconds, self.settings['simulation']['end'])
            requests = [self.job(period, state, controller, actual=True, end=end)
                        for state in self.bundle['networks'] for controller in set(methods.values())]
            results = self.executeJobs(requests)
            record = {'purpose': 'engineering preflight, not scientific comparison', 'seconds': end,
                      'jobs': len(results), 'passed': True}
            atomic_write_json(self.output / 'smoke.json', record)
            return record

    def run(self):
        with exclusiveRun(self.output):
            self.verifyFrozen()
            if self.settings['status'] != 'ready': raise ValueError('Draft design: check/smoke allowed; finalize config before run')
            worlds = read_json(self.output / 'worlds.json')
            rows = []
            for world_index, world in enumerate(worlds, 1):
                states = {method: PlanningState(self.settings['planning']['initial_state']) for method in methods}
                histories = {method: [] for method in methods}
                past_periods = []
                for stage, relative in enumerate(world['periods'], 1):
                    period = self.output / relative
                    requests = []
                    stages = []
                    for method, controller in methods.items():
                        state = states[method]
                        before = state.network
                        selected = 'carry'; decision = None
                        if method in ['long_only', 'coupled'] and stage in self.settings['planning']['reviews'] and not state.pending:
                            option, decision = self.forecast(world_index, stage, state.network, state.spent,
                                                            len(world['periods']) - stage + 1, past_periods, controller, histories[method])
                            state.commit(option); selected = option['id']
                        requests.append(self.job(period, state.network, controller, state.pending, actual=True))
                        stages.append({'period': stage, 'state_before': before, 'active': state.network,
                                       'action': selected, 'decision': decision, 'construction': state.pending is not None,
                                       'cost_to_date': state.spent, 'outcome': str(Path(requests[-1]['output']).relative_to(self.output))})
                    outcomes = self.executeJobs(requests)
                    for method, period_record in zip(methods, stages):
                        histories[method].append(period_record); states[method].finishPeriod()
                    past_periods.append(period)
                    atomic_write_json(self.output / 'progress.json', {'world': world['name'], 'period': stage,
                                                                     'completed_worlds': rows, 'current': histories})
                    print(f"Completed {world['name']} period {stage}/{len(world['periods'])}", flush=True)
                for method in methods:
                    outcomes = [read_json(self.output / record['outcome']) for record in histories[method]]
                    intended = sum(result['intended'] for result in outcomes)
                    rows.append({'world': world['name'], 'method': method, 'periods': histories[method],
                                 'burden': sum(result['total_burden'] for result in outcomes) / max(1, intended),
                                 'intended': intended, 'completed': sum(result['completed'] for result in outcomes),
                                 'cost': states[method].spent,
                                 'collisions': sum(result['collisions'] for result in outcomes),
                                 'teleports': sum(result['teleports'] for result in outcomes)})
                    if 'co2_mg' in outcomes[0]:rows[-1].update(co2_mg=sum(result['co2_mg'] for result in outcomes),
                        baseline_sunk_cost=self.settings['planning'].get('baseline_design', {}).get('shared_sunk_cost',0))
            if (self.output / 'awaiting_llm.json').exists():(self.output / 'awaiting_llm.json').unlink()
            atomic_write_json(self.output / 'results.json', rows)
            return rows
