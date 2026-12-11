"""Contracts of the configured procedure, independent of archived run directories."""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from lstdt.io import atomic_write_json, read_json
from lstdt.studies.demand import observedPaths
from lstdt.studies.planning import PlanningState, candidateOptions, scoreOption, selectOption
from lstdt.studies.runner import StudyRunner
from lstdt.studies.spec import StudySpec

root_dir = Path(__file__).resolve().parents[1]


class StudyWorkflowTests(unittest.TestCase):
    def testConfigsValidateAndTyposFail(self):
        for name in ['case_a.json', 'case_b.draft.json']:
            StudySpec.load(root_dir / 'configs/studies' / name, root_dir)
        spec = StudySpec.load(root_dir / 'configs/studies/case_a.json', root_dir)
        data = deepcopy(spec.data); data['forecast']['effrot'] = 8
        with self.assertRaisesRegex(ValueError, 'unknown'):
            StudySpec(data, root_dir, spec.asset_dir).validate()
        data = deepcopy(spec.data); data['planning']['reviews'] = [1, 4]
        with self.assertRaisesRegex(ValueError, 'Reviews'):
            StudySpec(data, root_dir, spec.asset_dir).validate()
        with self.assertRaisesRegex(ValueError, 'outside'):
            StudyRunner(spec, root_dir / 'unwanted_output')

    def testCommitmentCannotBeOverwrittenAndOpensAfterConstruction(self):
        plan = StudySpec.load(root_dir / 'configs/studies/case_a.json', root_dir).data['planning']
        action = next(row for row in candidateOptions(plan, 'original', 0, 3) if row['id'] == 'rebuild')
        action['construction_periods'] = 2
        state = PlanningState('original'); state.commit(action)
        self.assertEqual((state.network, state.spent), ('original', 45))
        with self.assertRaises(ValueError): state.commit(action)
        state.finishPeriod(); self.assertEqual(state.network, 'original')
        state.finishPeriod(); self.assertEqual(state.network, 'refined')
        self.assertIsNone(state.pending)
        self.assertEqual(scoreOption(action, 10, 100, 3), 70)
        self.assertEqual(selectOption([{'id':'hold','mean':5,'cost':0},{'id':'rebuild','mean':5,'cost':45}])['id'],'hold')
        self.assertEqual([row['id'] for row in candidateOptions(plan, 'coordinated', 1, 1)], ['hold'])

    def testDemandObservationWindowIsExplicit(self):
        self.assertEqual(observedPaths(['h1','h2'], [], 1), ['h1','h2'])
        self.assertEqual(observedPaths(['h1','h2'], ['p1','p2'], 1), ['p2'])
        self.assertEqual(observedPaths(['h1','h2'], ['p1','p2'], 0), ['h1','h2','p1','p2'])

    @unittest.skipUnless(shutil.which('sumo'), 'SUMO required')
    def testFourPeriodWorkflowResumeAndInputMutation(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            temporary = Path(temporary_dir)
            data = read_json(root_dir / 'configs/studies/case_b.draft.json')
            asset_dir = temporary / 'assets'
            shutil.copytree(root_dir / data['asset_dir'], asset_dir)
            for path in (asset_dir / 'periods').glob('*.json'):
                period = read_json(path); period['requests'] = [row for row in period['requests'] if row['due'] < 300]
                atomic_write_json(path, period)
            data.update(asset_dir=str(asset_dir), status='ready')
            data['simulation'].update(end=600, departure_end=300)
            data['short_term'].update(interval=100, horizon=100)
            data['forecast']['samples'] = 1
            data['worlds'] = data['worlds'][:1]
            data['worlds'][0]['rate'] = 240
            config_path = temporary / 'config.json'; atomic_write_json(config_path, data)
            spec = StudySpec.load(config_path, root_dir)
            runner = StudyRunner(spec, temporary / 'run'); runner.prepare()
            rows = runner.run()
            self.assertEqual(len(rows), 5)
            self.assertTrue(all(len(row['periods']) == 4 for row in rows))
            records = [read_json(path) for path in (runner.output / 'decisions').glob('*.json')]
            later = [record for record in records if '_p3_' in record['id']]
            self.assertTrue(later)
            self.assertTrue(all(record['observations'] == ['periods/w1/p2.json'] for record in later))
            before = {path: path.stat().st_mtime_ns for path in (runner.output / 'jobs').glob('*.json')}
            self.assertEqual(runner.run(), rows)
            self.assertEqual(before, {path: path.stat().st_mtime_ns for path in before})
            from lstdt.studies.report import buildReport
            self.assertTrue(Path(buildReport(runner)).is_file())
            target = runner.output / 'assets/weights_ns.json'; target.write_text('[]')
            with self.assertRaisesRegex(ValueError, 'Frozen input'):
                runner.verifyFrozen()

    @unittest.skipUnless((root_dir / 'scripts/experiments/case_a_short_simulation.py').is_file(),
                         'Frozen legacy Case A implementation not shipped in this focused release')
    @unittest.skipUnless(shutil.which('sumo'), 'SUMO required')
    def testExtractedRuntimeMatchesFrozenCaseA(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            for network, controller in [('original','fixed'),('original','native'),('original','forecast'),('coordinated','forecast'),('refined','forecast')]:
                outputs = []
                for implementation in ['frozen','library']:
                    path = Path(temporary_dir) / f'{implementation}_{network}_{controller}.json'
                    env = dict(os.environ); env['PYTHONPATH'] = str(root_dir / 'src')
                    result = subprocess.run(['/usr/bin/python3', __file__, 'parity', implementation, network, controller, str(path)], env=env, capture_output=True, text=True, timeout=180)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    outputs.append(read_json(path))
                self.assertEqual(outputs[0], outputs[1], f'{network}/{controller}')


def parityProbe(implementation, network, controller, output):
    from lstdt.studies.world import SumoWorld, advanceWorld
    from lstdt.studies.control import SimulationDecisionWorld
    data = read_json(root_dir / 'configs/studies/case_a.json')
    data['short_term']['use_actuated'] = False  # Explicit legacy mode for frozen Case A parity.
    asset_dir = root_dir / data['asset_dir']
    protocol = read_json(asset_dir / 'protocol.json'); protocol['end'] = 900
    prior = [asset_dir / 'periods' / f'observed_{index}.json' for index in [1,2]]
    period = read_json(prior[0]); folder = asset_dir / 'networks' / network
    network_controller = 'adaptive' if controller == 'native' else 'fixed'
    if implementation == 'frozen':
        sys.path.insert(0, str(root_dir / 'scripts/experiments'))
        from case_a_short_simulation import SimulationDecisionWorld as FrozenDecisionWorld
        from xian_case_a_control_check import NativeSignalWorld
        world = FrozenDecisionWorld(folder, protocol, period['seed'], prior) if controller == 'forecast' else NativeSignalWorld(folder, network_controller, protocol, period['seed'])
    else:
        world = SimulationDecisionWorld(folder, protocol, period['seed'], prior, data['short_term']) if controller == 'forecast' else SumoWorld(folder, network_controller, protocol, period['seed'])
    routes = read_json(folder / 'routes.json')
    demand = [{**row, 'route': routes[row['od_index']]} for row in period['requests'] if row['due'] < 900]
    try:
        advanceWorld(world, demand, 900)
        outcome = world.outcomes()
        for key in ['project','commit','events','valid']: outcome.pop(key,None)
        atomic_write_json(Path(output), {'outcome':outcome, 'state':world.signature(), 'requests':world.requests,
                                       'decisions':world.decisions if controller == 'forecast' else []})
    finally: world.close()


if __name__ == '__main__':
    if len(sys.argv)>1 and sys.argv[1]=='parity':parityProbe(*sys.argv[2:])
    else:unittest.main()
