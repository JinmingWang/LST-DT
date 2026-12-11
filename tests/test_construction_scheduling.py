"""Fixed-resource scheduling constraints and physical continuity."""
from dataclasses import asdict
from pathlib import Path
import copy
import unittest

from lstdt.io import read_json
from lstdt.studies.construction import ConstructionProject, WorkPlan, readWorkModel
from lstdt.studies.spec import StudySpec

root_dir = Path(__file__).resolve().parents[1]


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        self.data = read_json(root_dir/'configs/studies/case_d.json')
        self.model = readWorkModel(self.data['construction']['model'])
        self.normal = WorkPlan(1, ((300,1200,False),))

    def testRejectsExtraCapacityAndLongerShifts(self):
        for plan in [WorkPlan(2, ((300,1200,False),)),
                     WorkPlan(1, ((300,1200,False),(1800,2700,True)))]:
            with self.assertRaises(ValueError):plan.validate(self.model)
        WorkPlan(1, ((300,750,False),(1800,2250,True))).validate(self.model)

    def testNightShiftPreservesProgressAndCompletes(self):
        project = ConstructionProject(self.model,self.normal)
        project.advanceCycle()
        completed = project.state.completed_work
        project.commit(WorkPlan(1, ((1800,2700,True),)))
        self.assertEqual(project.state.completed_work,completed)
        state,segments = project.forecast(3)
        self.assertIsNotNone(state.finished_at)
        self.assertLessEqual(state.finished_at,14400)
        self.assertNotIn('extra_cost',asdict(state))
        self.assertTrue(all('charge' not in row for row in segments))
        self.assertEqual(project.state.completed_work,completed)

    def testSchedulingRejectsFinancialConfiguration(self):
        for key,value in [('budget',20),('baseline_design',{'description':'x','shared_sunk_cost':10})]:
            data=copy.deepcopy(self.data);data['planning'][key]=value
            with self.assertRaises(ValueError):StudySpec(data,root_dir,root_dir/data['asset_dir']).validate()


if __name__ == '__main__':unittest.main()
