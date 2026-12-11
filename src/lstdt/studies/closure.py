"""Shared physical closure and driver detour execution in actual/forecast worlds."""
from .routing import RoadRouter
import math


class RoadClosure:
    def __init__(self, simulator, network_path, edges, intervals):
        self.simulator = simulator
        self.router = RoadRouter(network_path)
        self.edges = frozenset(edges)
        if not self.edges or not self.edges <= self.router.edges.keys():
            raise ValueError('Closure must name passenger roads in the actual network')
        self.intervals = tuple(tuple(row) for row in intervals)
        previous_end = -1
        for start,end in self.intervals:
            if any(isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) for value in [start,end]):
                raise ValueError('Closure times must be finite numbers')
            if start < 0 or end <= start or start < previous_end:
                raise ValueError('Closure intervals must be ordered, positive and disjoint')
            previous_end = end
        self.original_permissions = {}
        for edge_id in sorted(self.edges):
            for index in range(simulator.edge.getLaneNumber(edge_id)):
                lane_id = f'{edge_id}_{index}'
                self.original_permissions[lane_id] = tuple(simulator.lane.getDisallowed(lane_id))
        self.closed = False
        self.transitions = []
        self.reroutes = 0
        self.entry_violations = []
        self.previous_roads = {}

    def beforeAdvance(self, now, closed_override=None):
        closed = any(start <= now < end for start,end in self.intervals) if closed_override is None else closed_override
        was_closed = self.closed
        if closed != self.closed:
            for lane_id,original in self.original_permissions.items():
                self.simulator.lane.setDisallowed(lane_id, sorted(set(original)|{'passenger'}) if closed else original)
            self.closed = closed
            self.transitions.append({'time':now,'closed':closed})
        # Vehicles already inside a link can leave it. Others reroute on their
        # current external link; vehicles crossing a junction retry next step.
        live_ids = self.simulator.vehicle.getIDList()
        current_roads = {}
        for vehicle_id in live_ids:
            road_id = self.simulator.vehicle.getRoadID(vehicle_id)
            current_roads[vehicle_id] = road_id
            previous = self.previous_roads.get(vehicle_id)
            if closed and was_closed and road_id in self.edges and previous is not None and previous != road_id:
                self.entry_violations.append({'time':now,'vehicle':vehicle_id,'edge':road_id})
            if not closed or road_id.startswith(':') or road_id not in self.router.edges:continue
            route = self.simulator.vehicle.getRoute(vehicle_id)
            route_index = self.simulator.vehicle.getRouteIndex(vehicle_id)
            remaining = route[max(0,route_index):]
            if self.edges.intersection(remaining[1:]):
                alternative = self.router.route(road_id,route[-1],self.edges-{road_id})
                self.simulator.vehicle.setRoute(vehicle_id,alternative)
                self.reroutes += 1
        self.previous_roads = current_roads

    def routeRequest(self, row):
        route = row['route']
        if self.closed and self.edges.intersection(route):
            return {**row,'route':self.router.route(route[0],route[-1],self.edges)}
        return row

    def signature(self):
        return {'closed':self.closed,'intervals':self.intervals,'edges':sorted(self.edges),
                'reroutes':self.reroutes,'previous_roads':dict(self.previous_roads),
                'transitions':list(self.transitions),'entry_violations':list(self.entry_violations)}
