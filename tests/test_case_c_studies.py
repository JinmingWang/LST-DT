"""Focused low-carbon contracts; no archived result dependencies."""
from copy import deepcopy
from pathlib import Path
import unittest
import tempfile
import shutil

from lstdt.io import atomic_write_json, read_json, sha256
from lstdt.studies.runner import StudyRunner
from lstdt.studies.llm import requireProposal, submitProposal, submitSelection, PlanningRequired
from lstdt.studies.design import buildLaneDesign

from lstdt.studies.green import EmissionMeter, SpeedAdvisor
from lstdt.studies.objective import rankMetrics
from lstdt.studies.spec import StudySpec

root_dir = Path(__file__).resolve().parents[1]


class FakeEdge:
    def getIDList(self):return ['road', ':junction']
    def getCO2Emission(self, key):return 100 if key == 'road' else 40
    def getNOxEmission(self, key):return 2
    def getLastStepVehicleNumber(self, key):return 1
    def getLastStepMeanSpeed(self, key):return 5
    def getLastStepHaltingNumber(self, key):return 0


class FakeVehicle:
    def __init__(self):self.maximum=11.;self.road='road';self.calls=[]
    def getIDList(self):return ['car']
    def getRoadID(self, key):return self.road
    def getMaxSpeed(self, key):return self.maximum
    def setMaxSpeed(self, key, speed):self.maximum=speed;self.calls.append(speed)
    def getNextTLS(self, key):return [('signal',0,50,'r')]


class FakeSimulation:
    def getTime(self):return 0


class FakeSignal:
    def getNextSwitch(self, key):return 20


class FakeSimulator:
    def __init__(self):
        self.edge=FakeEdge();self.vehicle=FakeVehicle();self.simulation=FakeSimulation();self.trafficlight=FakeSignal()


class CaseCContracts(unittest.TestCase):
    def testMassIntegratesSubsecondAndInternalEdges(self):
        meter=EmissionMeter(FakeSimulator())
        for _ in range(5):meter.sample(.2)
        self.assertAlmostEqual(meter.co2_mg,140)
        self.assertAlmostEqual(sum(meter.edge_co2.values()),140)
        self.assertAlmostEqual(meter.nox_mg,4)

    def testAdviceRespectsBoundsAndRestoresOnLeavingAndOff(self):
        simulator=FakeSimulator()
        settings={'edges':['road'],'cruise_speed':7,'min_speed':3,'compliance':1,'seed':1,'stop_buffer':10,'arrival_buffer':3}
        advisor=SpeedAdvisor(simulator,settings);advisor.mode='arrival';advisor.apply()
        self.assertEqual(simulator.vehicle.maximum,3)
        simulator.vehicle.road='elsewhere';advisor.apply();self.assertEqual(simulator.vehicle.maximum,11)
        simulator.vehicle.road='road';advisor.mode='cruise';advisor.apply();self.assertEqual(simulator.vehicle.maximum,7)
        advisor.mode='off';advisor.apply();self.assertEqual(simulator.vehicle.maximum,11)
        settings['compliance']=0;advisor.mode='arrival';advisor.apply();self.assertEqual(simulator.vehicle.maximum,11)

    def testCarbonCannotWinByHoldingTraffic(self):
        objective={'kind':'carbon','burden_tolerance':.1,'burden_allowance_seconds':0,'unfinished_allowance':0}
        metrics={'fast':{'burden':100,'unfinished':0,'intended':10,'co2_mg':100},
                 'smooth':{'burden':105,'unfinished':0,'intended':10,'co2_mg':80},
                 'held':{'burden':200,'unfinished':8,'intended':10,'co2_mg':10}}
        scores=rankMetrics(metrics,objective)
        self.assertEqual(min(scores,key=scores.get),'smooth')
        self.assertGreater(scores['held'][0],0)
        self.assertEqual(min(rankMetrics(metrics),key=rankMetrics(metrics).get),'fast')

    def testConfigRejectsStandingMenuAndInvalidAdvice(self):
        spec=StudySpec.load(root_dir/'configs/studies/case_c.engineering.json',root_dir)
        for name in ['case_c.draft.json','case_a.json','case_b.json']:
            StudySpec.load(root_dir/'configs/studies'/name,root_dir)
        data=deepcopy(spec.data);data['short_term']['speed_advice']['compliance']=2
        with self.assertRaisesRegex(ValueError,'bounds'):StudySpec(data,root_dir,spec.asset_dir).validate()
        data=deepcopy(spec.data);data['planning']['actions']=[{}]
        with self.assertRaisesRegex(ValueError,'fresh proposals'):StudySpec(data,root_dir,spec.asset_dir).validate()

    @unittest.skipUnless(shutil.which('sumo'), 'SUMO required')
    def testReviewMustUseFreshEvidenceAndFrozenSubmissions(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            temporary = Path(temporary_dir)
            spec = StudySpec.load(root_dir/'configs/studies/case_c.engineering.json',root_dir)
            runner = StudyRunner(spec,temporary/'run');runner.prepare();runner.verifyFrozen()
            packet = {'state':'basic','spent':0,'remaining':3}
            with self.assertRaises(PlanningRequired):requireProposal(runner,'unit_review',packet)
            folder=runner.output/'llm/unit_review'
            proposal={'author':'unit test fixture, not a scientific LLM decision','evidence_sha256':'wrong',
                      'analysis':'Test stale input rejection','designs':[],'actions':[]}
            proposal_path=temporary/'proposal.json';atomic_write_json(proposal_path,proposal)
            with self.assertRaisesRegex(ValueError,'Stale'):submitProposal(runner,'unit_review',proposal_path)
            proposal['evidence_sha256']=sha256(folder/'evidence.json');atomic_write_json(proposal_path,proposal)
            submitProposal(runner,'unit_review',proposal_path)
            runner.verifyFrozen()
            self.assertEqual(requireProposal(runner,'unit_review',packet)['actions'],[])
            with self.assertRaisesRegex(ValueError,'changed'):requireProposal(runner,'unit_review',{**packet,'spent':1})
            atomic_write_json(folder/'forecast.json',{'options':[{'id':'hold'}]})
            selection={'author':'unit test','forecast_sha256':sha256(folder/'forecast.json'),
                       'selected':'not_forecast','rationale':'test'}
            selection_path=temporary/'selection.json';atomic_write_json(selection_path,selection)
            with self.assertRaisesRegex(ValueError,'Unevaluated'):submitSelection(runner,'unit_review',selection_path)
            (folder/'proposal.json').write_text('{}')
            with self.assertRaisesRegex(ValueError,'changed'):runner.verifyFrozen()

    @unittest.skipUnless(shutil.which('netconvert'), 'netconvert required')
    def testLaneCompilerProducesConnectedLaneAndAdmissibleRoutes(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            temporary=Path(temporary_dir)
            spec=StudySpec.load(root_dir/'configs/studies/case_c.engineering.json',root_dir)
            runner=StudyRunner(spec,temporary/'run');runner.prepare();runner.verifyFrozen()
            with self.assertRaises(PlanningRequired):requireProposal(runner,'unit_design',{'state':'basic','spent':0,'remaining':3})
            folder=runner.output/'llm/unit_design'
            design_dir=buildLaneDesign(spec.asset_dir/'networks/basic',temporary/'design',{'258738962#0':2})
            proposal={'author':'unit test compiler fixture','evidence_sha256':sha256(folder/'evidence.json'),
                'analysis':'Tests actual geometry admission, not scientific option selection',
                'designs':[{'id':'unit_design','folder':str(design_dir),'geometry_id':'unit_design',
                            'rationale':'Test a connected lane','changes':{'258738962#0':2}}],
                'actions':[{'id':'widen','from':['basic'],'to':'unit_design','cost':12,'construction_periods':1,
                            'affected_edges':['258738962#0'],'speed_factor':.7}]}
            path=temporary/'proposal.json';atomic_write_json(path,proposal)
            submitProposal(runner,'unit_design',path);runner.verifyFrozen()
            self.assertIn('unit_design',runner.bundle['networks'])
            route_path=runner.output/'assets/networks/unit_design/routes.json';route_path.write_text('[]')
            with self.assertRaisesRegex(ValueError,'changed'):runner.verifyFrozen()

    @unittest.skipUnless(shutil.which('sumo'), 'SUMO required')
    def testActualRunWaitsForBothLLMGroupsAndResumes(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            temporary=Path(temporary_dir)
            spec=StudySpec.load(root_dir/'configs/studies/case_c.engineering.json',root_dir)
            data=deepcopy(spec.data);data['worlds'][0]['periods']=['stable'];data['planning']['reviews']=[1]
            runner=StudyRunner(StudySpec(data,root_dir,spec.asset_dir),temporary/'run');runner.prepare()
            for controller in ['fixed','forecast']:
                with self.assertRaises(PlanningRequired):runner.run()
                pending=read_json(runner.output/'awaiting_llm.json')
                self.assertEqual(pending['phase'],'proposal');self.assertTrue(pending['review'].endswith(controller))
                folder=runner.output/'llm'/pending['review']
                packet=read_json(folder/'evidence.json')
                self.assertTrue(all(row['path'].startswith('assets/periods/observed_') for row in packet['observations']))
                proposal={'author':'UNIT TEST FIXTURE, not scientific LLM output','evidence_sha256':sha256(folder/'evidence.json'),
                          'analysis':'Test hold-only handoff transport','designs':[],'actions':[]}
                path=temporary/'proposal.json';atomic_write_json(path,proposal);submitProposal(runner,pending['review'],path)
                with self.assertRaises(PlanningRequired):runner.run()
                self.assertEqual(read_json(runner.output/'awaiting_llm.json')['phase'],'selection')
                selection={'author':'UNIT TEST FIXTURE','forecast_sha256':sha256(folder/'forecast.json'),
                           'selected':'hold','rationale':'Hold-only test fixture'}
                path=temporary/'selection.json';atomic_write_json(path,selection);submitSelection(runner,pending['review'],path)
            rows=runner.run();self.assertEqual(len(rows),5)
            self.assertTrue(all(row['periods'][0]['active']=='basic' for row in rows))
            self.assertTrue(all(row['co2_mg']>0 for row in rows))
            self.assertFalse((runner.output/'awaiting_llm.json').exists())
            before={path:path.stat().st_mtime_ns for path in (runner.output/'jobs').glob('*.json')}
            self.assertEqual(runner.run(),rows)
            self.assertEqual(before,{path:path.stat().st_mtime_ns for path in before})
            from lstdt.studies.report import verifyResults
            self.assertTrue(verifyResults(runner,rows)['passed'])


if __name__=='__main__':unittest.main()
