"""Observed-only demand fitting; evaluation profiles never enter the fitter."""
import numpy as np
from lstdt.io import read_json


def samplePeriod(seed, weights, rate, shape, departure_end):
    rng = np.random.default_rng(seed)
    weights = np.array(weights, dtype=float); weights /= weights.sum()
    requests = []
    width = departure_end / len(shape)
    for interval, fraction in enumerate(shape):
        for _ in range(int(rng.poisson(rate * fraction))):
            requests.append({'due': min(round(float(interval * width + rng.uniform(0, width)), 2), departure_end - .01),
                             'od_index': int(rng.choice(len(weights), p=weights))})
    requests.sort(key=lambda row: row['due'])
    for index, row in enumerate(requests): row['id'] = f'veh_{index:05d}'
    return {'seed': int(seed), 'requests': requests}


def fitObserved(paths, od_count, departure_end, bins):
    requests = [row for path in paths for row in read_json(path)['requests']]
    counts = np.bincount([row['od_index'] for row in requests], minlength=od_count)
    temporal = np.bincount([min(bins - 1, int(row['due'] // (departure_end / bins))) for row in requests], minlength=bins)
    return {'od_alpha': (counts + 1.).tolist(), 'bin_alpha': (temporal + 2.).tolist(),
            'rate_shape': len(requests) + 20, 'rate_exposure': len(paths) + 20 / 1200}


def observedPaths(history, past_periods, window):
    # past_periods is a deliberately restricted interface: no sealed future list.
    return (past_periods[-window:] if window else history + past_periods) if past_periods else history


def sampleFutures(model, seed, count, departure_end):
    rng = np.random.default_rng(seed)
    futures = []
    for _ in range(count):
        weights = rng.dirichlet(model['od_alpha'])
        rate = float(rng.gamma(model['rate_shape'], 1 / model['rate_exposure']))
        shape = rng.dirichlet(model['bin_alpha'])
        futures.append(samplePeriod(int(rng.integers(10000000, 90000000)), weights, rate, shape, departure_end))
    return futures
