"""One compact report per configured study; only executed road changes get maps."""
from pathlib import Path
import xml.etree.ElementTree as element_tree

from lstdt.io import atomic_write_json, read_json, sha256
from .spec import methods
from .planning import PlanningState, candidateOptions, scoreOption, selectOption
from .objective import rankMetrics, meanMetrics
from .world import networkController

labels = {'fixed': 'Fixed-time', 'native': 'SUMO actuated', 'short_only': 'Short-term DT',
          'long_only': 'Long-term DT', 'coupled': 'Coupled DT'}
colors = dict(zip(methods, ['#798592', '#af74b8', '#497db8', '#d49436', '#087e75']))


def verifyResults(runner, rows):
    runner.verifyFrozen()
    worlds = read_json(runner.output / 'worlds.json')
    if len(rows) != len(worlds) * len(methods) or {(row['world'], row['method']) for row in rows} != {(world['name'], method) for world in worlds for method in methods}:
        raise ValueError('Incomplete or duplicated world/method cells')
    for row in rows:
        world = next(world for world in worlds if world['name'] == row['world'])
        if len(row['periods']) != len(world['periods']): raise ValueError('Missing periods')
        state = PlanningState(runner.settings['planning']['initial_state'])
        total = intended = completed = 0
        for index, stage in enumerate(row['periods']):
            if stage['state_before'] != state.network: raise ValueError('Planning state mismatch')
            expected_review = row['method'] in ['long_only', 'coupled'] and index + 1 in runner.settings['planning']['reviews'] and not state.pending
            if bool(stage['decision']) != expected_review: raise ValueError('Planning opportunity mismatch')
            if expected_review:
                record = read_json(runner.output / 'decisions' / (stage['decision'] + '.json'))
                planning = dict(runner.settings['planning'])
                if planning.get('mode') == 'llm_review':
                    planning['actions'] = read_json(runner.output / 'llm' / record['id'] / 'proposal.json')['actions']
                options = candidateOptions(planning, state.network, state.spent, len(world['periods']) - index)
                jobs = iter(record['jobs'])
                for option in options:
                    scores = []
                    for _ in range(runner.settings['forecast']['samples']):
                        values = []
                        for _ in range(2 if option['construction_periods'] else 1):
                            job_path = runner.output / next(jobs)
                            if job_path.with_suffix('.sha256').read_text().strip() != sha256(job_path): raise ValueError('Forecast output changed')
                            values.append(read_json(job_path))
                        scores.append(scoreOption(option, values[0]['burden'], values[-1]['burden'] if len(values) == 2 else 0, len(world['periods']) - index))
                        if runner.settings.get('objective', {}).get('kind') == 'carbon':
                            option.setdefault('forecast_metrics', []).append({key:scoreOption(option, values[0][key], values[-1][key], len(world['periods']) - index)
                                for key in ['burden', 'unfinished', 'intended', 'co2_mg']})
                    option['scores'] = scores; option['mean'] = sum(scores) / len(scores)
                    if 'forecast_metrics' in option:option['metrics'] = meanMetrics(option['forecast_metrics'])
                if runner.settings.get('objective', {}).get('kind') == 'carbon':
                    ranks = rankMetrics({option['id']:option['metrics'] for option in options}, runner.settings['objective'])
                    for option in options:option['rank'] = ranks[option['id']]
                if next(jobs, None) is not None or options != record['options']: raise ValueError('Forecast scoring mismatch')
                chosen = min(options,key=lambda option:(option.get('rank',option['mean']),option['id']!='hold',option['cost']))
                if planning.get('mode') == 'llm_review':
                    folder = runner.output / 'llm' / record['id']
                    selection = read_json(folder / 'selection.json')
                    forecast = read_json(folder / 'forecast.json')
                    if forecast['options'] != options or selection['forecast_sha256'] != sha256(folder / 'forecast.json'):raise ValueError('LLM forecast evidence mismatch')
                    chosen = next(option for option in options if option['id'] == selection['selected'])
                if record['selected'] != chosen['id'] or stage['action'] != chosen['id']: raise ValueError('Planning selection mismatch')
                state.commit(chosen)
            elif stage['action'] != 'carry': raise ValueError('Unscheduled planning action')
            if stage['active'] != state.network or stage['cost_to_date'] != state.spent or stage['construction'] != (state.pending is not None):
                raise ValueError('Construction or investment ledger mismatch')
            path = runner.output / stage['outcome']
            result = read_json(path)
            if path.with_suffix('.sha256').read_text().strip() != sha256(path): raise ValueError('Outcome changed')
            requests = read_json(runner.output / world['periods'][index])['requests']
            ledger = result['trips']
            if set(ledger['requests']) != {value['id'] for value in requests}: raise ValueError('Request IDs changed')
            routes = read_json(runner.output / 'assets' / runner.bundle['networks'][stage['active']]['folder'] / 'routes.json')
            for request in requests:
                actual = ledger['requests'][request['id']]
                if actual['due'] != request['due'] or actual['od_index'] != request['od_index'] or actual['route'] != routes[request['od_index']]:
                    raise ValueError('Unpaired request population or routes')
            burden = sum(ledger['arrivals'].get(request['id'], runner.settings['simulation']['end']) - request['due'] for request in requests)
            if abs(burden - result['total_burden']) > 1e-5: raise ValueError('Burden accounting mismatch')
            if result['controller'] != methods[row['method']]: raise ValueError('Controller substitution')
            expected_controller = networkController(methods[row['method']], runner.settings['short_term'])
            folder = runner.output / 'assets' / runner.bundle['networks'][stage['active']]['folder']
            if result['network_controller'] != expected_controller or result['network_hash'] != sha256(folder / f'{expected_controller}.net.xml'):
                raise ValueError('Signal execution backend mismatch')
            for decision in result['short_decisions']:
                if runner.settings.get('objective', {}).get('kind') == 'carbon' and decision['scores'] != rankMetrics(decision['metrics'], runner.settings['objective']):raise ValueError('Carbon short forecast scoring mismatch')
                if not decision['all_branch_starts_identical'] or decision['scores'][decision['action']] != min(decision['scores'].values()):
                    raise ValueError('Short forecast selection or isolation failure')
            if 'co2_mg' in result:
                if abs(sum(result['edge_co2_mg'].values()) - result['co2_mg']) > 1e-4:raise ValueError('Emission ledger mismatch')
                if abs(result['emission_trace'][-1][1] - result['co2_mg']) > 1e-4:raise ValueError('Emission trace mismatch')
            total += burden; intended += len(requests); completed += len(ledger['arrivals'])
            state.finishPeriod()
        if row['cost'] != state.spent: raise ValueError('Investment total mismatch')
        if abs(row['burden'] - total / max(1, intended)) > 1e-6 or row['intended'] != intended or row['completed'] != completed:
            raise ValueError('Summary accounting mismatch')
    return {'passed': True, 'world_method_cells': len(rows), 'all_worlds_included': True}


def buildReport(runner):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.collections import LineCollection
    import numpy as np
    rows = read_json(runner.output / 'results.json')
    verification = verifyResults(runner, rows)
    output = runner.output / 'report'; output.mkdir(exist_ok=True)
    summary = []
    for method in methods:
        group = [row for row in rows if row['method'] == method]
        count = sum(row['intended'] for row in group)
        summary.append({'method': method, 'burden': float(np.mean([row['burden'] for row in group])),
                        'completion': sum(row['completed'] for row in group) / max(1, count),
                        'cost': float(np.mean([row['cost'] for row in group])),
                        'collisions': sum(row['collisions'] for row in group),
                        'teleports': sum(row['teleports'] for row in group)})
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.7), layout='constrained')
    for method in methods:
        curves = []
        for row in [row for row in rows if row['method'] == method]:
            elapsed = 0; values = []; times = []
            for index, stage in enumerate(row['periods']):
                trace = read_json(runner.output / stage['outcome'])['trace']
                times.extend(index + sample[0] / runner.settings['simulation']['end'] for sample in trace)
                values.extend((elapsed + sample[1]) / max(1, row['intended']) / 60 for sample in trace)
                elapsed += trace[-1][1]
            curves.append(values)
        axes[0].plot(times, np.mean(curves, axis=0), label=labels[method], color=colors[method])
    axes[0].set(xlabel='Independent operating periods', ylabel='Cumulative minutes per requested trip')
    axes[0].legend(frameon=False, fontsize=8)
    for index, result in enumerate(summary):
        axes[1].bar(index, 100 * result['completion'], color=colors[result['method']])
    axes[1].set(xticks=range(5), xticklabels=['Fixed', 'Native', 'Short', 'Long', 'Coupled'], ylabel='Completed (%)', ylim=(0, 100))
    fig.savefig(output / 'results.png', dpi=170); plt.close(fig)
    initial = runner.settings['planning']['initial_state']
    initial_geometry = runner.bundle['networks'][initial]['geometry_id']
    geometries = {initial_geometry: initial}
    applications = {}
    for row in rows:
        for stage in row['periods']:
            geometry = runner.bundle['networks'][stage['active']]['geometry_id']
            if geometry != initial_geometry:
                geometries[geometry] = stage['active']
                applications.setdefault(geometry, []).append(f"{row['world']} / {row['method']} / P{stage['period']}")
    maps = []
    for index, (geometry, state) in enumerate(geometries.items()):
        network = element_tree.parse(runner.output / 'assets' / runner.bundle['networks'][state]['folder'] / 'fixed.net.xml').getroot()
        fig, ax = plt.subplots(figsize=(6, 6), layout='constrained')
        segments = [[tuple(map(float, value.split(','))) for value in edge.find('lane').get('shape').split()]
                    for edge in network.findall('edge') if not edge.get('id').startswith(':')]
        road_edges = [edge for edge in network.findall('edge') if not edge.get('id').startswith(':')]
        original_tree = element_tree.parse(runner.output / 'assets' / runner.bundle['networks'][initial]['folder'] / 'fixed.net.xml').getroot()
        original_counts = {edge.get('id'):len(edge.findall('lane')) for edge in original_tree.findall('edge')}
        changed = [len(edge.findall('lane')) != original_counts.get(edge.get('id')) for edge in road_edges]
        ax.add_collection(LineCollection(segments, colors=['#d16a2f' if value else '#72888c' for value in changed],
                                        linewidths=[max(.6,len(edge.findall('lane'))*.5) for edge in road_edges]))
        ax.autoscale(); ax.set_aspect('equal'); ax.set_title('Original network' if index == 0 else f'Applied geometry: {geometry}')
        path = f'network_{index}.png'; fig.savefig(output / path, dpi=160); plt.close(fig)
        maps.append((path, 'Original network' if index == 0 else '; '.join(applications[geometry])))
    lines = [f"# {runner.settings['name']}", '', 'Five paired groups; every DT decision uses future simulation.', '',
             '| Method | Burden (s/request) | Completion | Investment | Collision count | Teleports |',
             '|---|---:|---:|---:|---:|---:|']
    for result in summary:
        lines.append(f"| {labels[result['method']]} | {result['burden']:.2f} | {100*result['completion']:.2f}% | {result['cost']:.1f} | {result['collisions']} | {result['teleports']} |")
    lines += ['', 'Worlds have equal weight for burden; completion pools all requests. Events do not exclude worlds.', '', '![Results](results.png)', '',
              '| World | Method | Period | Active configuration | Action | Construction | Cost to date |', '|---|---|---:|---|---|---|---:|']
    for row in rows:
        if row['method'] in ['long_only', 'coupled']:
            for stage in row['periods']:
                lines.append(f"| {row['world']} | {row['method']} | {stage['period']} | {stage['active']} | {stage['action']} | {stage['construction']} | {stage['cost_to_date']} |")
    for path, caption in maps: lines += ['', caption, '', f'![{caption}]({path})']
    lines += ['', 'Only actually used road geometries are plotted. Control architecture changes alone do not create another road map.', '',
              'This is a new configured run, not a replacement for the frozen 2026-10-03 Case A evidence. Periods start empty; long-term commitments persist. Exact current-state observation, finite forecast effort and synthetic demand remain assumptions.', '']
    (output / 'RESULTS.md').write_text('\n'.join(lines))
    if 'co2_mg' in rows[0]:
        buildCarbonReport(runner, rows, summary, output)
    atomic_write_json(output / 'summary.json', summary)
    atomic_write_json(output / 'verification.json', verification)
    return str(output / 'RESULTS.md')


def buildCarbonReport(runner, rows, summary, output):
    import matplotlib.pyplot as plt
    fig, axes = plt.subplots(1, 3, figsize=(14, 4.5), layout='constrained')
    for result in summary:
        group = [row for row in rows if row['method'] == result['method']]
        result['co2_kg'] = sum(row['co2_mg'] for row in group) / 1e6
        result['baseline_sunk_cost'] = runner.settings['planning'].get('baseline_design', {}).get('shared_sunk_cost', 0)
        for row in group:
            elapsed = 0.; times = []; carbon = []
            for index, stage in enumerate(row['periods']):
                trace = read_json(runner.output / stage['outcome'])['emission_trace']
                times.extend(index + sample[0] / runner.settings['simulation']['end'] for sample in trace)
                carbon.extend((elapsed + sample[1]) / 1e6 for sample in trace)
                elapsed += trace[-1][1]
            axes[0].plot(times, carbon, color=colors[row['method']], label=labels[row['method']] if row == group[0] else None)
        axes[1].scatter(result['burden'], result['co2_kg'], s=65, color=colors[result['method']])
        axes[1].annotate(labels[result['method']], (result['burden'],result['co2_kg']), fontsize=7, xytext=(3,4),textcoords='offset points')
    axes[0].set(xlabel='Independent periods', ylabel='Cumulative modeled CO2 (kg)')
    axes[0].legend(fontsize=7,frameon=False)
    axes[1].set(xlabel='Burden (s/request)', ylabel='Modeled CO2 (kg; all worlds)')
    axes[2].bar(range(5),[100*row['completion'] for row in summary],color=[colors[row['method']] for row in summary])
    axes[2].set(xticks=range(5),xticklabels=['Fixed','Native','Short','Long','Coupled'],ylabel='Completed requests (%)',ylim=(0,100))
    fig.savefig(output / 'carbon.png',dpi=170);plt.close(fig)
    with (output / 'RESULTS.md').open('a') as stream:
        stream.write('\n## Carbon and common baseline design\n\nAll groups start from the same basic corridor. The common sunk investment is separate from incremental planning costs.\n\n![Carbon and service](carbon.png)\n\n| Method | Modeled CO2 (kg) | Completion | Common sunk cost | Incremental cost |\n|---|---:|---:|---:|---:|\n')
        for row in summary:stream.write(f"| {labels[row['method']]} | {row['co2_kg']:.3f} | {row['completion']:.1%} | {row['baseline_sunk_cost']} | {row['cost']} |\n")
        stream.write('\nModeled on-network tailpipe emissions only. Lower totals with incomplete service are not automatically carbon savings; pending requests and teleport gaps have no invented emissions. This run does not establish lifecycle carbon or real-world compliance.\n')
