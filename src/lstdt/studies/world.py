"""Single-process SUMO adapter for independent representative periods.

No experiment orchestration or checkpoint restoration lives in this adapter.
Forecast isolation is owned by the short-term controller.
"""
from pathlib import Path
import os
import sys

from .green import EmissionMeter


def simulationModule():
    tools_dir = Path(os.environ.get('SUMO_HOME', '/usr/share/sumo')) / 'tools'
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))
    import libsumo
    return libsumo


def networkController(controller, settings=None):
    return 'adaptive' if controller == 'native' or (controller == 'forecast' and (settings or {}).get('use_actuated', True)) else 'fixed'


class SumoWorld:
    def __init__(self, directory, controller, protocol, seed):
        self.directory = Path(directory)
        self.protocol = protocol
        self.controller = controller
        self.simulator = simulationModule()
        self.requests = {}
        self.arrivals = {}
        self.collisions = 0
        self.teleports = 0
        command = ['sumo', '-n', str(self.directory / f'{controller}.net.xml'),
                   '-r', str(self.directory / 'types.rou.xml'),
                   '--step-length', str(protocol['step_length']), '--seed', str(seed),
                   '--time-to-teleport', '-1', '--collision.check-junctions', 'true',
                   '--no-step-log', 'true', '--duration-log.disable', 'true', '--no-warnings', 'true',
                   '--save-state.rng', 'true', '--save-state.precision', '16', '--thread-rngs', '1']
        self.simulator.start(command)
        self.signal_ids = sorted(self.simulator.trafficlight.getIDList())
        self.emission_meter = EmissionMeter(self.simulator) if protocol.get("emissions") else None

    def close(self):
        self.simulator.close()

    def addRequest(self, row, restoring=False):
        if row['id'] in self.requests and not restoring:
            raise ValueError('Duplicate demand request')
        route_id = 'route_' + row['id']
        if route_id not in self.simulator.route.getIDList():
            self.simulator.route.add(route_id, row['route'])
        self.simulator.vehicle.add(row['id'], route_id, typeID='car', depart='now', departLane='best', departSpeed='0')
        self.requests[row['id']] = dict(row)

    def beforeAdvance(self, now):
        if getattr(self, 'work_execution', None):self.work_execution.advanceTo(now)
        elif getattr(self, 'road_closure', None):self.road_closure.beforeAdvance(now)

    def outcomes(self, begin=0):
        now = self.simulator.simulation.getTime()
        relevant = {key: row for key, row in self.requests.items() if self.arrivals.get(key, now) > begin}
        total = sum(max(0, self.arrivals.get(key, now) - max(begin, row['due'])) for key, row in relevant.items())
        result = {'burden': total / max(1, len(relevant)), 'total_burden': total, 'intended': len(relevant),
                'completed': sum(key in self.arrivals for key in relevant),
                'unfinished': sum(key not in self.arrivals for key in relevant),
                'collisions': self.collisions, 'teleports': self.teleports}
        if self.emission_meter:
            result.update(self.emission_meter.metrics())
            live = set(self.simulator.vehicle.getIDList())
            pending = set(self.simulator.simulation.getPendingVehicles())
            result.update(pending_count=len(pending), on_road_count=len(live),
                          unlocated_count=len(set(self.requests) - set(self.arrivals) - live - pending))
        return result

    def signature(self):
        return {'vehicles': {key: [self.simulator.vehicle.getLaneID(key),
                                   round(self.simulator.vehicle.getLanePosition(key), 6),
                                   round(self.simulator.vehicle.getSpeed(key), 6)]
                             for key in sorted(self.simulator.vehicle.getIDList())},
                'pending': sorted(self.simulator.simulation.getPendingVehicles()),
                'signals': {key: [self.simulator.trafficlight.getPhase(key),
                                  round(self.simulator.trafficlight.getNextSwitch(key), 6)] for key in self.signal_ids},
                'arrivals': dict(self.arrivals)}

    def step(self):
        self.simulator.simulationStep()
        if self.emission_meter:
            self.emission_meter.sample(self.protocol["step_length"])
        now = self.simulator.simulation.getTime()
        self.arrivals.update({key: now for key in self.simulator.simulation.getArrivedIDList()})
        self.collisions += self.simulator.simulation.getCollidingVehiclesNumber()
        self.teleports += self.simulator.simulation.getStartingTeleportNumber()
        if getattr(self, 'work_execution', None):self.work_execution.advanceTo(now)


def advanceWorld(world, future, end, callback=None):
    index = 0
    while world.simulator.simulation.getTime() < end - 1e-6:
        now = world.simulator.simulation.getTime()
        before_advance = getattr(world,'beforeAdvance',None)
        if before_advance is not None:before_advance(now)
        while index < len(future) and future[index]['due'] <= now + 1e-7:
            row = future[index]
            if getattr(world, 'road_closure', None):row = world.road_closure.routeRequest(row)
            world.addRequest(row)
            index += 1
        if callback:
            callback(world, now)
        world.step()
