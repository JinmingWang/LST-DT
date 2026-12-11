"""Check detours on the actual retained Xi'an connections and vehicle permissions."""
import json
from pathlib import Path
import unittest

from lstdt.studies.routing import RoadRouter


class StudyRoutingTests(unittest.TestCase):
    def setUp(self):
        folder = Path(__file__).resolve().parents[1]/'data/processed/xian_case_b/networks/original'
        self.router = RoadRouter(folder/'fixed.net.xml')
        self.routes = json.loads((folder/'routes.json').read_text())

    def testClosureRetainsEveryODAndUsesRealMovements(self):
        closed = {'258738682#5'}
        audit = self.router.auditClosure(self.routes,closed)
        self.assertEqual(audit['unreachable_od_indices'],[])
        self.assertGreater(audit['affected_od_count'],50)
        self.assertGreater(sum(row['added_m'] for row in audit['affected'])/len(audit['affected']),500)
        for row in audit['affected']:
            route = row['detour'];original = self.routes[row['od_index']]
            self.assertEqual((route[0],route[-1]),(original[0],original[-1]))
            self.assertFalse(set(route)&closed)
            for origin,destination in zip(route,route[1:]):
                self.assertIn(destination,self.router.adjacency[origin])

    def testNoRouteIsReportedInsteadOfDroppingRequests(self):
        origin,destination = self.routes[0][0],self.routes[0][-1]
        with self.assertRaises(ValueError):self.router.route(origin,destination,[destination])
        with self.assertRaises(ValueError):self.router.route(origin,destination,self.router.adjacency[origin])

    def testCachedRouteCannotBeMutatedByCaller(self):
        origin,destination = self.routes[0][0],self.routes[0][-1]
        route = self.router.route(origin,destination)
        expected = list(route);route.clear()
        self.assertEqual(self.router.route(origin,destination),expected)


if __name__ == '__main__':unittest.main()
