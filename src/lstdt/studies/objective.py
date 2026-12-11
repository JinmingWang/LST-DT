"""Common forecast objectives: traffic burden, or carbon within service tolerance."""
import math


def rankMetrics(metrics, objective=None):
    if not objective or objective['kind'] == 'traffic':
        return {key: value['burden'] for key, value in metrics.items()}
    best_burden = min(value['burden'] for value in metrics.values())
    least_unfinished = min(value['unfinished'] for value in metrics.values())
    burden_limit = best_burden * (1 + objective['burden_tolerance']) + objective['burden_allowance_seconds']
    unfinished_limit = least_unfinished + objective['unfinished_allowance']
    scores = {}
    for key, value in metrics.items():
        if any(not math.isfinite(value[field]) or value[field] < 0 for field in ['burden', 'unfinished', 'co2_mg']):
            raise ValueError('Invalid forecast metric')
        violation = max(0, value['burden'] - burden_limit) / max(1, burden_limit)
        violation += max(0, value['unfinished'] - unfinished_limit) / max(1, value['intended'])
        # If no option meets both constraints, minimize normalized service violation first.
        scores[key] = [violation, value['co2_mg']]
    return scores


def meanMetrics(values):
    return {key: sum(row[key] for row in values) / len(values)
            for key in ['burden', 'unfinished', 'intended', 'co2_mg']}
