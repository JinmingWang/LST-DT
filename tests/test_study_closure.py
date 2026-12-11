"""Real SUMO closure and fork checks; no scientific planning submissions."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

root_dir = Path(__file__).resolve().parents[1]


class StudyClosureTests(unittest.TestCase):
    def testActualAndForecastExecuteClosuresAndRestorePermissions(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            for mode in ['native','forecast']:
                output = Path(temporary_dir)/f'{mode}.json'
                env = dict(os.environ, PYTHONPATH=str(root_dir/'src'))
                process = subprocess.run(['/usr/bin/python3',__file__,mode,str(output)],
                                         env=env,cwd=root_dir,capture_output=True,text=True,timeout=180)
                self.assertEqual(process.returncode,0,process.stderr)
                result = json.loads(output.read_text())
                self.assertEqual(result['intended'],result['requested'])
                self.assertGreater(result['detoured_requests'],0)
                self.assertEqual(result['entry_violations'],[])
                self.assertTrue(result['permissions_restored'])
                self.assertEqual(result['transitions'],[{'time':0.0,'closed':True},{'time':180.0,'closed':False}])
                if mode=='forecast':
                    self.assertGreater(result['decisions'],0)
                    self.assertTrue(result['branch_isolation'])


def runProbe(mode, output):
    from lstdt.studies.world import SumoWorld,advanceWorld
    from lstdt.studies.control import SimulationDecisionWorld
    from lstdt.studies.closure import RoadClosure
    from lstdt.io import read_json,atomic_write_json
    asset_dir=root_dir/'data/processed/xian_case_b';folder=asset_dir/'networks/original'
    config=read_json(root_dir/'configs/studies/case_b.json')
    protocol={**read_json(asset_dir/'protocol.json'),**config['simulation'],'end':600,'emissions':False}
    history=[asset_dir/'periods/observed_1.json',asset_dir/'periods/observed_2.json']
    period=read_json(history[0]);routes=read_json(folder/'routes.json')
    demand=[{**row,'route':routes[row['od_index']]} for row in period['requests'] if row['due']<300]
    settings={**config['short_term'],'interval':120,'horizon':180,'use_actuated':True}
    world=(SumoWorld(folder,'adaptive',protocol,period['seed']) if mode=='native' else
           SimulationDecisionWorld(folder,protocol,period['seed'],history,settings))
    try:
        world.road_closure=RoadClosure(world.simulator,folder/'adaptive.net.xml',['258738682#5'],[(0,180)])
        advanceWorld(world,demand,600)
        result={**world.outcomes(),'requested':len(demand),
                'detoured_requests':sum(row['route']!=routes[row['od_index']] for row in world.requests.values()),
                'permissions_restored':all(tuple(world.simulator.lane.getDisallowed(key))==value
                    for key,value in world.road_closure.original_permissions.items()),
                'transitions':world.road_closure.transitions,'entry_violations':world.road_closure.entry_violations}
        if mode=='forecast':
            result.update(decisions=len(world.decisions),branch_isolation=all(row['all_branch_starts_identical'] for row in world.decisions))
        atomic_write_json(Path(output),result)
    finally:world.close()


if __name__=='__main__':
    if len(sys.argv)==3:runProbe(sys.argv[1],sys.argv[2])
    else:unittest.main()
