"""Small engineering-only fixture for resource handoffs and resumable SUMO jobs.

Automatic fixture submissions here must never populate a scientific run.
"""
from pathlib import Path
import shutil
import tempfile
import unittest

from lstdt.io import read_json,atomic_write_json,sha256
from lstdt.studies.spec import StudySpec
from lstdt.studies.construction_runner import ConstructionStudyRunner
from lstdt.studies.llm import PlanningRequired,submitSelection

root_dir=Path(__file__).resolve().parents[1]


class ConstructionWorkflowTests(unittest.TestCase):
    def testEngineeringFixtureResumesEveryHandoffAndKeepsProgress(self):
        self.runEngineeringHandoffs(False)

    def testApiBridgeResumesEveryHandoffAndKeepsProgress(self):
        self.runEngineeringHandoffs(True)

    def testSchedulingManualHandoffs(self):
        self.runEngineeringHandoffs(False, scheduling=True)

    def testSchedulingApiHandoffs(self):
        self.runEngineeringHandoffs(True, scheduling=True)

    def runEngineeringHandoffs(self, use_api, scheduling=False):
        with tempfile.TemporaryDirectory(prefix='lstdt-construction-test-') as temporary_dir:
            temporary=Path(temporary_dir);data=read_json(root_dir/'configs/studies/case_b.draft.json')
            assets=temporary/'assets';shutil.copytree(root_dir/data['asset_dir'],assets)
            for path in (assets/'periods').glob('*.json'):
                period=read_json(path);period['requests']=period['requests'][:8]
                for index,row in enumerate(period['requests']):row['due']=index*20.
                atomic_write_json(path,period)
            data.update(asset_dir=str(assets),status='ready',name='construction_engineering_fixture')
            data['simulation'].update(end=300,departure_end=180,step_length=1,trace_interval=30)
            data['short_term'].update(interval=120,horizon=60)
            data['forecast']['samples']=1
            data['planning'].update(mode='llm_review',actions=[],reviews=[1,2],budget=100)
            profile=next(iter(data['profiles']))
            data['worlds']=[{'name':'engineering_fixture','seed':9811,'rate':100,'periods':[profile]*3}]
            data['construction']={'model':{'total_work':.04,'cycle_seconds':300,'base_rate_per_hour':1,
                'crew_exponent':.7,'max_crews':3,'setup_seconds':10,'clearance_seconds':10,
                'extra_crew_cost_per_hour':2,'night_cost_per_crew_hour':1,'mobilization_cost_per_crew':.1,
                'schedule_change_cost':.1,'night_productivity':.8,'night_windows':[[150,240]]},
                'normal_plan':{'crews':1,'windows':[[30,120,False]]},'closed_edges':['258738682#5'],
                'cost_weight':1,'common_cost':10}
            if scheduling:
                work=data['construction'];work['mode']='scheduling'
                for key in ['cost_weight','common_cost']:del work[key]
                for key in ['extra_crew_cost_per_hour','night_cost_per_crew_hour','mobilization_cost_per_crew','schedule_change_cost','max_crews','crew_exponent']:del work['model'][key]
                work['model'].update(fixed_crews=1,max_window_seconds=90,permitted_windows=[[30,120],[150,240]])
                del data['planning']['budget']
            spec=StudySpec(data,root_dir,assets);spec.validate()
            runner=ConstructionStudyRunner(spec,temporary/'run');runner.prepare()
            proposals=selections=0
            for _ in range(12):
                try:
                    rows=runner.run();break
                except PlanningRequired:
                    pending=read_json(runner.output/'awaiting_llm.json');review=pending['review']
                    folder=runner.output/'llm'/review
                    if pending['phase']=='proposal':
                        submission={'author':'ENGINEERING TEST FIXTURE, not a scientific LLM proposal',
                            'evidence_sha256':sha256(folder/'evidence.json'),'analysis':'Test construction handoff only.',
                            'options':[{'id':'test_resources','plan':{'crews':2,'windows':[[30,120,False]]},
                                        'rationale':'Test resource progress and cost.'}]}
                        if scheduling:
                            submission['options'][0]['plan']={'crews':1,'windows':[[150,240,True]]}
                        path=temporary/'proposal.json';atomic_write_json(path,submission)
                        if use_api:
                            from test_study_llm_api import FakeClient
                            from lstdt.studies.llm_api import performLlmStep
                            performLlmStep(runner,FakeClient({key:submission[key] for key in ['analysis','options']}))
                        else:runner.submitProposal(review,path)
                        proposals+=1
                    else:
                        option='test_resources' if '_p2_' in review else 'hold'
                        submission={'author':'ENGINEERING TEST FIXTURE','forecast_sha256':sha256(folder/'forecast.json'),
                                    'selected':option,'rationale':'Exercise a known transition; no scientific interpretation.'}
                        path=temporary/'selection.json';atomic_write_json(path,submission)
                        if use_api:
                            from test_study_llm_api import FakeClient
                            from lstdt.studies.llm_api import performLlmStep
                            performLlmStep(runner,FakeClient({key:submission[key] for key in ['selected','rationale']}))
                        else:submitSelection(runner,review,path)
                        selections+=1
            else:self.fail('Workflow did not complete')
            self.assertEqual(proposals,4);self.assertEqual(selections,4)
            self.assertEqual(len(rows),5)
            for row in rows:
                self.assertIsNotNone(row['finished_at'])
                if row['method'] in ['long_only','coupled']:
                    self.assertGreater(row['periods'][1]['state_before']['completed_work'],0)
                    if not scheduling:self.assertGreater(row['cost'],0)
                elif not scheduling:self.assertEqual(row['cost'],0)
                if scheduling:self.assertNotIn('cost',row)
            self.assertEqual(rows,runner.run())
            from lstdt.studies.construction_report import buildConstructionReport
            report=Path(buildConstructionReport(runner))
            self.assertTrue(report.exists())
            self.assertTrue(read_json(report.parent/'verification.json')['passed'])
            self.assertEqual((report.parent/'cost_benefit.png').exists(),not scheduling)
            if scheduling:
                for folder in (runner.output/'llm').iterdir():
                    forecast=read_json(folder/'forecast.json')
                    self.assertNotIn('budget',read_json(folder/'evidence.json'))
                    for option in forecast['options']:
                        self.assertEqual(option['mean']['score'],option['mean']['traffic_hours'])
                        self.assertNotIn('total_cost',option['mean'])
                for row in rows:
                    for stage in row['periods']:
                        result=read_json(runner.output/stage['outcome'])
                        self.assertNotIn('extra_cost',result['work_project']['state'])


if __name__=='__main__':unittest.main()
