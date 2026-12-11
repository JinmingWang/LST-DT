"""Permission-aware static detours on real SUMO edge connections.

This is a common driver routing rule, not a planning decision. Closed links
are excluded; endpoints and vehicle class remain unchanged. No invented roads.
"""
import heapq
import xml.etree.ElementTree as element_tree


def allowsPassenger(lane):
    allowed = lane.get('allow', '').split()
    disallowed = lane.get('disallow', '').split()
    return (not allowed or 'passenger' in allowed or 'all' in allowed) and not {'all','passenger'}.intersection(disallowed)


class RoadRouter:
    def __init__(self, network_path):
        root = element_tree.parse(network_path).getroot()
        self.edges = {}
        lane_access = {}
        for edge in root.findall('edge'):
            edge_id = edge.get('id')
            if edge_id.startswith(':'):continue
            lanes = [lane for lane in edge.findall('lane') if allowsPassenger(lane)]
            if not lanes:continue
            self.edges[edge_id] = {'length':float(lanes[0].get('length')),
                                  'seconds':min(float(lane.get('length'))/float(lane.get('speed')) for lane in lanes)}
            lane_access[edge_id] = {lane.get('index') for lane in lanes}
        self.adjacency = {key:set() for key in self.edges}
        for row in root.findall('connection'):
            origin = row.get('from');destination = row.get('to')
            if (origin in self.edges and destination in self.edges
                and row.get('fromLane') in lane_access[origin] and row.get('toLane') in lane_access[destination]):
                self.adjacency[origin].add(destination)
        self.cache = {}

    def route(self, origin, destination, closed=()):
        closed = frozenset(closed)
        key = (origin,destination,closed)
        if key in self.cache:return list(self.cache[key])
        if origin not in self.edges or destination not in self.edges or origin in closed or destination in closed:
            raise ValueError('Closed or inaccessible OD endpoint')
        pending = [(self.edges[origin]['seconds'],origin)]
        distances = {origin:self.edges[origin]['seconds']};parents = {}
        while pending:
            distance,current = heapq.heappop(pending)
            if distance != distances[current]:continue
            if current == destination:
                result = [current]
                while result[-1] != origin:result.append(parents[result[-1]])
                result.reverse();self.cache[key] = tuple(result)
                return result
            for following in sorted(self.adjacency[current] - closed):
                candidate = distance + self.edges[following]['seconds']
                if candidate < distances.get(following,float('inf')):
                    distances[following] = candidate;parents[following] = current
                    heapq.heappush(pending,(candidate,following))
        raise ValueError(f'No passenger detour from {origin} to {destination}')

    def length(self, route):
        return sum(self.edges[key]['length'] for key in route)

    def auditClosure(self, routes, closed):
        affected = [];unreachable = []
        for index, route in enumerate(routes):
            if not set(route).intersection(closed):continue
            try:
                detour = self.route(route[0],route[-1],closed)
                affected.append({'od_index':index,'original_m':self.length(route),'detour_m':self.length(detour),
                                 'added_m':self.length(detour)-self.length(route),'detour':detour})
            except ValueError:
                unreachable.append(index)
        return {'closed_edges':list(closed),'affected_od_count':len(affected)+len(unreachable),
                'unreachable_od_indices':unreachable,'affected':affected}
