"""Auditable, resumable handoff to the session LLM; no automatic proposal fallback."""
from copy import deepcopy
from pathlib import Path
import shutil
import tempfile

from lstdt.io import atomic_write_json, read_json, sha256
from .spec import StudySpec, checkKeys, identifier


class PlanningRequired(RuntimeError):
    pass


def freezePacket(path, packet):
    if path.exists():
        if read_json(path) != packet:raise ValueError('Planning evidence changed on resume')
    else:atomic_write_json(path, packet)
    return sha256(path)


def verifySubmissions(runner):
    for path in sorted((runner.output / 'llm').glob('*/api/*/receipt.json')):
        for relative, expected in read_json(path)['hashes'].items():
            if sha256(runner.output / relative) != expected:raise ValueError('LLM API audit changed')
    for path in sorted((runner.output / 'llm').glob('*/accepted.json')):
        record = read_json(path)
        for relative, expected in record['hashes'].items():
            if sha256(runner.output / relative) != expected:raise ValueError('LLM submission or design changed')
        runner.bundle['networks'].update(record['networks'])
    for path in sorted((runner.output / 'llm').glob('*/selection.receipt.json')):
        receipt = read_json(path)
        for relative, expected in receipt['hashes'].items():
            if sha256(runner.output / relative) != expected:raise ValueError('LLM selection changed')


def requireProposal(runner, review_id, packet):
    folder = runner.output / 'llm' / review_id
    packet_hash = freezePacket(folder / 'evidence.json', packet)
    accepted_path = folder / 'accepted.json'
    if not accepted_path.exists():
        atomic_write_json(runner.output / 'awaiting_llm.json', {'review': review_id, 'phase': 'proposal',
                          'evidence': str(folder / 'evidence.json'), 'sha256': packet_hash})
        raise PlanningRequired(f'LLM proposal required: {folder / "evidence.json"}')
    submission = read_json(folder / 'proposal.json')
    if submission['evidence_sha256'] != packet_hash:raise ValueError('Proposal uses stale evidence')
    return submission


def submitProposal(runner, review_id, proposal_path):
    identifier(review_id)
    runner.verifyFrozen()
    folder = runner.output / 'llm' / review_id
    evidence = read_json(folder / 'evidence.json')
    if (folder / 'accepted.json').exists():raise ValueError('Proposal already frozen')
    proposal = read_json(Path(proposal_path))
    checkKeys(proposal, ['author', 'evidence_sha256', 'analysis', 'designs', 'actions'])
    if not proposal['author'].strip() or not proposal['analysis'].strip():raise ValueError('LLM author and evidence analysis required')
    if proposal['evidence_sha256'] != sha256(folder / 'evidence.json'):raise ValueError('Stale proposal evidence')
    data = deepcopy(runner.settings)
    data['planning'].pop('mode', None)
    data['planning']['actions'] = proposal['actions']
    new_networks = {}
    staged = []
    # Validate the complete proposed bundle before exposing any design to simulations.
    with tempfile.TemporaryDirectory(prefix='lstdt-design-validation-') as temporary_dir:
        asset_dir = Path(temporary_dir) / 'assets'
        shutil.copytree(runner.output / 'assets', asset_dir)
        bundle = deepcopy(runner.bundle)
        for design in proposal['designs']:
            checkKeys(design, ['id', 'folder', 'geometry_id', 'rationale', 'changes'])
            name = design['id']; identifier(name); identifier(design['geometry_id'])
            if name in bundle['networks']:raise ValueError('Design IDs cannot replace existing assets')
            if not design['rationale'].strip() or not design['changes']:raise ValueError('Concrete design and rationale required')
            source = Path(design['folder']).resolve()
            relative = f'networks/{name}'
            destination = asset_dir / relative
            destination.mkdir(parents=True)
            for file_name in ['fixed.net.xml', 'adaptive.net.xml', 'routes.json', 'types.rou.xml']:
                shutil.copyfile(source / file_name, destination / file_name)
            initial = runner.output / 'assets' / runner.bundle['networks'][runner.settings['planning']['initial_state']]['folder']
            if sha256(destination / 'types.rou.xml') != sha256(initial / 'types.rou.xml'):
                raise ValueError('Planning cannot change the common fleet')
            new_networks[name] = {'folder': relative, 'geometry_id': design['geometry_id']}
            bundle['networks'][name] = new_networks[name]
            staged.append(relative)
        atomic_write_json(asset_dir / 'bundle.json', bundle)
        StudySpec(data, runner.spec.project_root, asset_dir).validate()
        for action in proposal['actions']:
            if action['from'] != [evidence['state']]:raise ValueError('Proposals must address the current review state')
            if action['cost'] + evidence['spent'] > data['planning']['budget']:raise ValueError('Proposal exceeds remaining budget')
            if action['construction_periods'] >= evidence['remaining']:raise ValueError('Proposal cannot open within evaluation horizon')
        used = {action['to'] for action in proposal['actions']}
        if not set(new_networks) <= used:raise ValueError('Unused submitted design')
        for relative in staged:
            if (runner.output / 'assets' / relative).exists():raise ValueError('Design destination already exists')
        for relative in staged:shutil.copytree(asset_dir / relative, runner.output / 'assets' / relative)
    atomic_write_json(folder / 'proposal.json', proposal)
    paths = [folder / 'proposal.json', folder / 'evidence.json']
    for relative in staged:paths.extend((runner.output / 'assets' / relative).iterdir())
    record = {'networks': new_networks,
              'hashes': {str(path.relative_to(runner.output)): sha256(path) for path in paths}}
    atomic_write_json(folder / 'accepted.json', record)
    return {'accepted': review_id, 'designs': list(new_networks), 'actions': len(proposal['actions'])}


def requireSelection(runner, review_id, forecast):
    folder = runner.output / 'llm' / review_id
    forecast_hash = freezePacket(folder / 'forecast.json', forecast)
    selection_path = folder / 'selection.json'
    if not selection_path.exists():
        atomic_write_json(runner.output / 'awaiting_llm.json', {'review': review_id, 'phase': 'selection',
                          'evidence': str(folder / 'forecast.json'), 'sha256': forecast_hash})
        raise PlanningRequired(f'LLM forecast interpretation required: {folder / "forecast.json"}')
    selection = read_json(selection_path)
    if selection['forecast_sha256'] != forecast_hash:raise ValueError('Stale selection')
    return next(row for row in forecast['options'] if row['id'] == selection['selected'])


def submitSelection(runner, review_id, selection_path):
    identifier(review_id); runner.verifyFrozen()
    folder = runner.output / 'llm' / review_id
    forecast_path = folder / 'forecast.json'
    selection = read_json(Path(selection_path))
    checkKeys(selection, ['author', 'forecast_sha256', 'selected', 'rationale'])
    if not selection['author'].strip() or not selection['rationale'].strip():raise ValueError('LLM interpretation required')
    if selection['forecast_sha256'] != sha256(forecast_path):raise ValueError('Stale forecast')
    if selection['selected'] not in {row['id'] for row in read_json(forecast_path)['options']}:raise ValueError('Unevaluated option')
    target = folder / 'selection.json'
    if target.exists():raise ValueError('Selection already frozen')
    atomic_write_json(target, selection)
    paths = [target, forecast_path]
    atomic_write_json(folder / 'selection.receipt.json', {'hashes': {str(path.relative_to(runner.output)):sha256(path) for path in paths}})
    return {'selected': selection['selected'], 'review': review_id}
