"""Isolated simulation job. The parent orchestrator never owns a SUMO instance."""
from pathlib import Path
import sys
import time

from lstdt.io import atomic_write_json, read_json, sha256
from .control import SimulationDecisionWorld
from .world import SumoWorld, advanceWorld, networkController


def executeJob(request):
    folder = Path(request['network'])
    protocol = dict(request['protocol'])
    protocol.update(request['simulation'])
    protocol['emissions'] = request.get('objective', {}).get('kind') == 'carbon' or bool(request.get('short_term', {}).get('speed_advice'))
    protocol['objective'] = request.get('objective', {'kind': 'traffic'})
    if request.get('arrival_calendar'):protocol['arrival_calendar']=request['arrival_calendar']
    if request.get('end') is not None: protocol['end'] = request['end']
    period = read_json(Path(request['period']))
    routes = read_json(folder / 'routes.json')
    demand = [{**row, 'route': routes[row['od_index']]} for row in period['requests'] if row['due'] < protocol['end']]
    controller = request['controller']
    network_controller = networkController(controller, request['short_term'])
    world = (SimulationDecisionWorld(folder, protocol, period['seed'], [Path(path) for path in request['history']], request['short_term'])
             if controller == 'forecast' else SumoWorld(folder, network_controller, protocol, period['seed']))
    started = time.monotonic()
    if request.get('work_project'):
        from .construction import readWorkModel,WorkPlan,readWorkState,ConstructionProject
        from .closure import RoadClosure
        from .work_execution import WorkExecution
        settings = request['work_project']
        def readPlan(value):
            return WorkPlan(value['crews'],tuple(tuple(row) for row in value['windows']))
        model = readWorkModel(settings['model'])
        project = ConstructionProject(model,readPlan(settings['normal_plan']))
        project.plan = readPlan(settings['plan']);project.plan.validate(model)
        project.state = readWorkState(settings['state'])
        world.road_closure = RoadClosure(world.simulator,folder/f'{network_controller}.net.xml',settings['closed_edges'],[])
        world.work_execution = WorkExecution(project,world.road_closure,protocol['step_length'])
    trace = []
    emission_trace = []
    edge_metrics = {edge_id: {"queue_vehicle_seconds": 0., "vehicle_seconds": 0., "max_queue": 0}
                    for edge_id in world.simulator.edge.getIDList() if not edge_id.startswith(":")} if request['actual'] else {}
    try:
        action = request.get('construction')
        if action:
            for edge_id in action['affected_edges']:
                for index in range(world.simulator.edge.getLaneNumber(edge_id)):
                    lane_id = f'{edge_id}_{index}'
                    speed = min(world.simulator.lane.getMaxSpeed(lane_id), protocol['vehicle']['maxSpeed'])
                    world.simulator.lane.setMaxSpeed(lane_id, speed * action['speed_factor'])
        def observeWorld(live_world, now):
            if request['actual'] and abs(now / protocol['trace_interval'] - round(now / protocol['trace_interval'])) < 1e-7:
                burden = sum(live_world.arrivals.get(key, now) - row['due'] for key, row in live_world.requests.items())
                trace.append([now, burden, len(live_world.arrivals)])
                if live_world.emission_meter:emission_trace.append([now, live_world.emission_meter.co2_mg, len(live_world.arrivals)])
                if now > 0:
                    for edge_id, metrics in edge_metrics.items():
                        queued = live_world.simulator.edge.getLastStepHaltingNumber(edge_id)
                        metrics['queue_vehicle_seconds'] += queued * protocol['trace_interval']
                        metrics['vehicle_seconds'] += live_world.simulator.edge.getLastStepVehicleNumber(edge_id) * protocol['trace_interval']
                        metrics['max_queue'] = max(metrics['max_queue'], queued)
        advanceWorld(world, demand, protocol['end'], observeWorld)
        observeWorld(world, protocol['end'])
        result = {**world.outcomes(), 'fingerprint': request['fingerprint'], 'controller': controller,
                  'network_hash': sha256(folder / f'{network_controller}.net.xml'),
                  'network_controller': network_controller,
                  'use_actuated': controller == 'forecast' and request['short_term'].get('use_actuated', True),
                  'period_hash': sha256(Path(request['period'])), 'seconds': time.monotonic() - started,
                  'trace': trace, 'short_decision_count': len(world.decisions) if controller == 'forecast' else 0,
                  'short_branch_count': sum(row['branches'] for row in world.decisions) if controller == 'forecast' else 0}
        if getattr(world,'work_execution',None):
            result['work_project'] = world.work_execution.signature()
            result['closure'] = world.road_closure.signature()
        if world.emission_meter:
            result.update(emission_trace=emission_trace, emission_scope='modeled on-network tailpipe; pending and teleport gaps not imputed',
                          speed_advice_commands=world.speed_advisor.commands if controller == 'forecast' and world.speed_advisor else 0)
            if request['actual']:result['edge_co2_mg'] = world.emission_meter.edge_co2
        if request['actual']:
            result['edge_metrics'] = edge_metrics
            result['short_decisions'] = world.decisions if controller == 'forecast' else []
            result['trips'] = {'requests': world.requests, 'arrivals': world.arrivals}
        if result['intended'] != len(demand) or result['completed'] + result['unfinished'] != len(demand):
            raise ValueError('Demand accounting mismatch')
        return result
    finally:
        world.close()


def main():
    request = read_json(Path(sys.argv[1]))
    atomic_write_json(Path(request['output']), executeJob(request))


if __name__ == '__main__': main()
