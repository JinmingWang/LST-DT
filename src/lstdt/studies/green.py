"""Modeled tailpipe accounting and bounded, compliant-driver speed advice.

Advice changes the desired maximum speed of a reproducible subset of vehicles.
SUMO's existing car-following, acceleration and right-of-way constraints remain
active. This is an idealized driver-response model, not observed compliance.
"""
import hashlib
import math


class EmissionMeter:
    def __init__(self, simulator):
        self.simulator = simulator
        self.edge_ids = list(simulator.edge.getIDList())  # Include internal junction lanes.
        self.co2_mg = 0.
        self.nox_mg = 0.
        self.distance_m = 0.
        self.idle_seconds = 0.
        self.edge_co2 = {key: 0. for key in self.edge_ids}

    def sample(self, step_length):
        for key in self.edge_ids:
            co2_rate = self.simulator.edge.getCO2Emission(key)
            nox_rate = self.simulator.edge.getNOxEmission(key)
            if not math.isfinite(co2_rate) or not math.isfinite(nox_rate) or co2_rate < 0 or nox_rate < 0:
                raise ValueError('Emission rate missing or invalid')
            mass = co2_rate * step_length
            self.co2_mg += mass
            self.nox_mg += nox_rate * step_length
            self.edge_co2[key] += mass
            count = self.simulator.edge.getLastStepVehicleNumber(key)
            self.distance_m += max(0, self.simulator.edge.getLastStepMeanSpeed(key)) * count * step_length
            self.idle_seconds += self.simulator.edge.getLastStepHaltingNumber(key) * step_length

    def metrics(self):
        return {'co2_mg': self.co2_mg, 'nox_mg': self.nox_mg,
                'distance_m_sampled': self.distance_m, 'idle_vehicle_seconds': self.idle_seconds}


class SpeedAdvisor:
    def __init__(self, simulator, settings):
        self.simulator = simulator
        self.settings = settings
        self.mode = 'off'
        self.original_limits = {}
        self.active = set()
        self.commands = 0

    def compliant(self, vehicle_id):
        digest = hashlib.sha256(f"{self.settings['seed']}:{vehicle_id}".encode()).digest()
        return int.from_bytes(digest[:8], 'big') / 2**64 < self.settings['compliance']

    def apply(self):
        vehicle_api = self.simulator.vehicle
        live_ids = set(vehicle_api.getIDList())
        for key in self.active - live_ids:
            self.original_limits.pop(key, None)
        self.active.intersection_update(live_ids)
        now = self.simulator.simulation.getTime()
        for key in sorted(live_ids):
            road = vehicle_api.getRoadID(key)
            eligible = self.mode != 'off' and road in self.settings['edges'] and self.compliant(key)
            if not eligible:
                if key in self.active:
                    vehicle_api.setMaxSpeed(key, self.original_limits.pop(key))
                    self.active.remove(key)
                continue
            if key not in self.original_limits:
                self.original_limits[key] = vehicle_api.getMaxSpeed(key)
            target = min(self.original_limits[key], self.settings['cruise_speed'])
            if self.mode == 'arrival':
                signals = vehicle_api.getNextTLS(key)
                if signals:
                    signal_id, _, distance, state = signals[0]
                    wait = self.simulator.trafficlight.getNextSwitch(signal_id) - now
                    # A red phase ending is not assumed to be the vehicle's next green.
                    # Aim for a smooth approach, update again; never bypass a red signal.
                    if state not in 'gG' and wait > 0 and distance > self.settings['stop_buffer']:
                        target = min(target, max(self.settings['min_speed'],
                                     (distance - self.settings['stop_buffer']) / (wait + self.settings['arrival_buffer'])))
            vehicle_api.setMaxSpeed(key, target)
            self.active.add(key)
            self.commands += 1
