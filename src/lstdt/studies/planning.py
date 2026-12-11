"""Data-defined action menu, commitment lifecycle, and common forecast scoring."""
from dataclasses import dataclass


def candidateOptions(settings, state, spent, remaining):
    options = [{'id': 'hold', 'to': state, 'cost': 0, 'construction_periods': 0,
                'affected_edges': [], 'speed_factor': 1}]
    return options + [dict(row) for row in settings['actions'] if state in row['from']
                      and row['to'] != state and spent + row['cost'] <= settings['budget']
                      and row['construction_periods'] < remaining]


def scoreOption(option, post, works, remaining):
    duration = option['construction_periods']
    return (duration * works + (remaining - duration) * post) / remaining


def selectOption(options):
    return min(options, key=lambda row: (row['mean'], row['id'] != 'hold', row['cost']))


@dataclass
class PlanningState:
    network: str
    spent: float = 0
    pending: dict | None = None
    construction_left: int = 0

    def commit(self, option):
        if self.pending: raise ValueError('An active construction commitment cannot be overwritten')
        self.spent += option['cost']
        if option['construction_periods']:
            self.pending = option
            self.construction_left = option['construction_periods']
        else:
            self.network = option['to']

    def finishPeriod(self):
        if self.pending:
            self.construction_left -= 1
            if self.construction_left == 0:
                self.network = self.pending['to']
                self.pending = None
