"""Engineering invariants, not CASE D scientific proposals or conclusions."""
from dataclasses import replace
import unittest

from lstdt.studies.construction import WorkModel, WorkPlan, ConstructionProject


class ConstructionProjectTests(unittest.TestCase):
    def setUp(self):
        self.model = WorkModel(total_work=10, cycle_seconds=86400, base_rate_per_hour=1,
            crew_exponent=.7, max_crews=3, setup_seconds=1800, clearance_seconds=900,
            extra_crew_cost_per_hour=2, night_cost_per_crew_hour=1,
            mobilization_cost_per_crew=3, schedule_change_cost=4, night_productivity=.8,
            night_windows=((0,8*3600),))
        self.normal = WorkPlan(1, ((8*3600, 16*3600, False),))

    def testNormalWorkAndEarlyClearance(self):
        project = ConstructionProject(self.model,self.normal)
        first = project.advanceCycle()
        self.assertEqual(project.state.completed_work,7.25)
        self.assertEqual(first[0]['open_from'],16*3600)
        second = project.advanceCycle()
        self.assertEqual(project.state.completed_work,10)
        self.assertEqual(project.state.finished_at,86400+11.5*3600)
        self.assertEqual(second[0]['open_from']-second[0]['work_until'],900)
        self.assertEqual(project.state.extra_cost,0)
        self.assertEqual(project.advanceCycle(),[])

    def testResourcesHaveDiminishingReturnsAndChargeOnce(self):
        project = ConstructionProject(self.model,self.normal)
        accelerated = WorkPlan(2,self.normal.windows)
        self.assertEqual(project.commit(accelerated),3)
        self.assertEqual(project.commit(accelerated),0)
        segment = project.advanceCycle()[0]
        self.assertGreater(10/2**.7,10/2)
        self.assertAlmostEqual(segment['work_until']-segment['work_from'],10/2**.7*3600)
        self.assertAlmostEqual(project.state.extra_cost,3+2*(.75+10/2**.7))
        cost = project.state.extra_cost
        project.advanceCycle()
        self.assertEqual(project.state.extra_cost,cost)

    def testNightWorkCostsAndProgressAreNotFree(self):
        project = ConstructionProject(self.model,self.normal)
        project.commit(WorkPlan(1,((0,8*3600,True),)))
        segment = project.advanceCycle()[0]
        self.assertAlmostEqual(segment['work'],7.25*.8)
        self.assertEqual(project.state.extra_cost,4+8)
        self.assertEqual(segment['closed_from'],0)
        self.assertEqual(segment['work_from'],1800)

    def testReviewKeepsProgressAndSunkCosts(self):
        project = ConstructionProject(self.model,self.normal)
        project.advanceCycle()
        project.commit(WorkPlan(2,self.normal.windows))
        segment = project.advanceCycle()[0]
        self.assertAlmostEqual(segment['work'],2.75)
        self.assertAlmostEqual(project.state.extra_cost,3+2*(.75+2.75/2**.7))
        with self.assertRaises(ValueError):project.commit(self.normal)

    def testForecastDoesNotMutateActual(self):
        project = ConstructionProject(self.model,self.normal)
        state,segments = project.forecast(3)
        self.assertEqual(state.completed_work,10)
        self.assertEqual(len(segments),2)
        self.assertEqual(project.state.time,0)
        self.assertEqual(project.state.completed_work,0)
        self.assertEqual(project.state.events,[])

    def testRejectImpossibleWindowsAndResourceModels(self):
        for plan in [WorkPlan(4,self.normal.windows),WorkPlan(True,self.normal.windows),
                     WorkPlan(1,()),WorkPlan(1,((0,2700,False),)),
                     WorkPlan(1,((0,5000,False),(4000,8000,True))),
                     WorkPlan(1,((0,90000,False),)),WorkPlan(1,((0,5000,1),))]:
            with self.assertRaises(ValueError):plan.validate(self.model)
        for change in [{'crew_exponent':1.1},{'total_work':float('nan')},
                       {'night_productivity':0},{'clearance_seconds':-1}]:
            with self.assertRaises(ValueError):replace(self.model,**change)

    def testCannotRelabelNightToAvoidPremium(self):
        for plan in [WorkPlan(1,((0,8*3600,False),)),
                     WorkPlan(1,((8*3600,16*3600,True),)),
                     WorkPlan(1,((7*3600,10*3600,False),))]:
            with self.assertRaises(ValueError):plan.validate(self.model)

    def testCannotMoveConstructionToUnmodeledDrainWindow(self):
        model=replace(self.model,permitted_windows=((8*3600,16*3600),))
        self.normal.validate(model)
        with self.assertRaises(ValueError):WorkPlan(1,((17*3600,20*3600,False),)).validate(model)


if __name__ == '__main__':unittest.main()
