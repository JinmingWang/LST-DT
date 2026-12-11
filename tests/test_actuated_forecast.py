"""Forecast-selected actuated policies: defaults, timing preservation and parity."""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from lstdt.io import read_json
from lstdt.studies.spec import StudySpec
from lstdt.studies.world import networkController

root_dir = Path(__file__).resolve().parents[1]


class ActuatedForecastTests(unittest.TestCase):
    def testDefaultAndStrictBoolean(self):
        spec = StudySpec.load(root_dir/'configs/studies/case_c.engineering.json',root_dir)
        data = deepcopy(spec.data);data['short_term'].pop('use_actuated')
        StudySpec(data,root_dir,spec.asset_dir).validate()
        self.assertEqual(networkController('forecast',data['short_term']),'adaptive')
        for value in ['true',1,None]:
            data['short_term']['use_actuated']=value
            with self.assertRaisesRegex(ValueError,'boolean'):StudySpec(data,root_dir,spec.asset_dir).validate()
        self.assertEqual(networkController('forecast',{'use_actuated':False}),'fixed')
        self.assertEqual(networkController('native',{'use_actuated':False}),'adaptive')
        self.assertEqual(networkController('fixed',{'use_actuated':True}),'fixed')

    @unittest.skipUnless(shutil.which('sumo'),'SUMO required')
    def testRealNativeParityAndForecastUpdates(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            outputs={}
            for mode in ['native','retain','optimize','worker_actual','worker_forecast','worker_legacy']:
                path=Path(temporary_dir)/f'{mode}.json'
                env=dict(os.environ);env['PYTHONPATH']=str(root_dir/'src')
                process=subprocess.run(['/usr/bin/python3',__file__,mode,str(path)],env=env,capture_output=True,text=True,timeout=180)
                self.assertEqual(process.returncode,0,process.stderr)
                outputs[mode]=read_json(path)
            self.assertEqual(outputs['native']['outcome'],outputs['retain']['outcome'])
            self.assertEqual(outputs['native']['state'],outputs['retain']['state'])
            self.assertTrue(outputs['optimize']['same_phase_clock_after_update'])
            self.assertTrue(outputs['optimize']['all_actuated'])
            self.assertTrue(outputs['optimize']['decision_count']>0)
            self.assertTrue(outputs['optimize']['all_branches_identical'])
            self.assertEqual(outputs['optimize']['native_recovery_speed_mode'],'off')
            for mode in ['worker_actual','worker_forecast']:
                self.assertEqual(outputs[mode]['network_controller'],'adaptive')
                self.assertTrue(outputs[mode]['use_actuated'])
                self.assertGreater(outputs[mode]['short_branch_count'],0)
            self.assertEqual(outputs['worker_actual']['network_hash'],outputs['worker_forecast']['network_hash'])
            self.assertEqual(outputs['worker_legacy']['network_controller'],'fixed')
            self.assertFalse(outputs['worker_legacy']['use_actuated'])


def runProbe(mode, path):
    from lstdt.io import atomic_write_json
    from lstdt.studies.control import SimulationDecisionWorld
    from lstdt.studies.world import SumoWorld,advanceWorld
    config=read_json(root_dir/'configs/studies/case_c.engineering.json')
    asset_dir=root_dir/config['asset_dir'];folder=asset_dir/'networks/basic'
    protocol={**read_json(asset_dir/'protocol.json'),**config['simulation'],'end':240,'emissions':True,'objective':config['objective']}
    settings=deepcopy(config['short_term']);settings.pop('use_actuated');settings.update(interval=60,horizon=60)
    if mode=='retain':settings.pop('speed_advice')
    history=[asset_dir/'periods/observed_1.json',asset_dir/'periods/observed_2.json']
    if mode.startswith('worker_'):
        from lstdt.studies.worker import executeJob
        settings['use_actuated'] = mode != 'worker_legacy'
        result = executeJob({'network':str(folder),'protocol':protocol,'simulation':config['simulation'],
            'objective':config['objective'],'short_term':settings,'controller':'forecast',
            'period':str(history[0]),'history':[str(value) for value in history],'end':120,
            'actual':mode == 'worker_actual','fingerprint':'unit-test'})
        atomic_write_json(Path(path), result)
        return
    period=read_json(history[0]);routes=read_json(folder/'routes.json')
    demand=[{**row,'route':routes[row['od_index']]} for row in period['requests'] if row['due']<240]
    world=SumoWorld(folder,'adaptive',protocol,period['seed']) if mode=='native' else SimulationDecisionWorld(folder,protocol,period['seed'],history,settings)
    extra={}
    try:
        if mode=='retain':world.makeCandidates=lambda programs:{'retain':programs}
        if mode=='optimize':
            world.branch_mode=True
            for _ in range(7):world.step()
            clocks=lambda:{key:(world.simulator.trafficlight.getPhase(key),world.simulator.trafficlight.getSpentDuration(key),world.simulator.trafficlight.getNextSwitch(key)) for key in world.signal_ids}
            before=clocks();programs=world.getPrograms();plan=world.makeCandidates(programs)['responsive']
            world.applyPrograms(plan,{})
            assert all(abs(world.getPrograms()[key]['max_gap']-plan[key]['max_gap'])<1e-8 for key in plan)
            extra['same_phase_clock_after_update']=before==clocks()
            world.applyPrograms(world.nominal,{})
            world.branch_mode=False
        advanceWorld(world,demand,240)
        if mode=='optimize':
            extra.update(all_actuated=all(logic.type==3 for key in world.signal_ids for logic in world.simulator.trafficlight.getAllProgramLogics(key)),
                         decision_count=len(world.decisions),all_branches_identical=all(row['all_branch_starts_identical'] for row in world.decisions),
                         native_recovery_speed_mode=world.decisions[0]['speed_modes']['basic_actuated'])
        atomic_write_json(Path(path),{'outcome':world.outcomes(),'state':world.signature(),**extra})
    finally:world.close()


if __name__=='__main__':
    import sys
    if len(sys.argv)==3:runProbe(sys.argv[1],sys.argv[2])
    else:unittest.main()
