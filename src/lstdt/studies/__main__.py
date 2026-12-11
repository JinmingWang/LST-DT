"""Friendly entry point: check, prepare, smoke, run, status, report."""
import argparse
import json
from pathlib import Path

from lstdt.io import read_json
from lstdt.project import find_project_root
from .runner import StudyRunner
from .llm import PlanningRequired, submitProposal, submitSelection
from .runner import exclusiveRun
from .spec import StudySpec


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run the shared five-group study procedure from a JSON configuration.')
    parser.add_argument('command', choices=['check', 'prepare', 'smoke', 'run', 'status', 'report', 'submit-proposal', 'submit-selection', 'llm-step'])
    parser.add_argument('config', type=Path)
    parser.add_argument('--output', type=Path, help='Run directory outside the source workspace; required except for check')
    parser.add_argument('--project-root', type=Path, default=Path.cwd())
    parser.add_argument('--seconds', type=int, default=600, help='Smoke duration only; never changes a scientific run')
    parser.add_argument('--review', help='Review ID from awaiting_llm.json')
    parser.add_argument('--submission', type=Path, help='LLM-authored proposal or selection JSON')
    parser.add_argument('--llm-config', type=Path, help='API provider JSON; optional automatic review bridge for run')
    parser.add_argument('--preview', action='store_true', help='llm-step only: write exact prompt without an API call')
    parser.add_argument('--max-llm-calls', type=int, default=24, help='Maximum API calls per run invocation')
    args = parser.parse_args(argv)
    try:
        if args.max_llm_calls <= 0:raise ValueError('max-llm-calls must be positive')
        if args.preview and args.command != 'llm-step':raise ValueError('preview requires llm-step')
        spec = StudySpec.load(args.config, find_project_root(args.project_root))
        if args.command == 'check':
            result = {'valid': True, 'name': spec.data['name'], 'status': spec.data['status'],
                      'worlds': len(spec.data['worlds']), 'periods': len(spec.data['worlds'][0]['periods']), 'groups': 5}
        else:
            if not args.output: parser.error('--output is required')
            if 'construction' in spec.data:
                from .construction_runner import ConstructionStudyRunner
                runner = ConstructionStudyRunner(spec,args.output)
            else:runner = StudyRunner(spec, args.output)
            if args.command == 'prepare':
                runner.prepare(); result = {'status': 'prepared', 'output': str(runner.output)}
            elif args.command == 'smoke':
                if args.seconds <= 0: raise ValueError('Smoke seconds must be positive')
                result = runner.smoke(args.seconds)
            elif args.command in ['submit-proposal', 'submit-selection']:
                if not args.review or not args.submission:raise ValueError('review and submission required')
                with exclusiveRun(runner.output):
                    if 'construction' in spec.data and args.command == 'submit-proposal':
                        result=runner.submitProposal(args.review,args.submission)
                    else:result = (submitProposal if args.command == 'submit-proposal' else submitSelection)(runner, args.review, args.submission)
            elif args.command == 'llm-step':
                if not args.llm_config:raise ValueError('llm-step requires --llm-config')
                from .llm_api import ChatCompletionClient, performLlmStep
                client = ChatCompletionClient(read_json(args.llm_config))
                with exclusiveRun(runner.output):
                    result = performLlmStep(runner, client, preview=args.preview)
            elif args.command == 'run':
                client = None
                if args.llm_config:
                    from .llm_api import ChatCompletionClient, performLlmStep
                    client = ChatCompletionClient(read_json(args.llm_config))
                calls = 0
                while True:
                    try:
                        rows = runner.run(); result = {'status': 'complete', 'cells': len(rows)}
                        break
                    except PlanningRequired:
                        if client is None:raise
                        if calls >= args.max_llm_calls:
                            result = {'status': 'awaiting_llm', 'reason': 'API call limit reached', 'calls': calls}
                            break
                        with exclusiveRun(runner.output):
                            performLlmStep(runner, client)
                        calls += 1
            elif args.command == 'status':
                runner.verifyFrozen()
                result = {'status': 'complete' if (runner.output / 'results.json').exists() else 'prepared_or_running'}
                if (runner.output / 'awaiting_llm.json').exists():
                    result.update(status='awaiting_llm', planning=read_json(runner.output / 'awaiting_llm.json'))
                if (runner.output / 'progress.json').exists():
                    progress = read_json(runner.output / 'progress.json')
                    result.update(world=progress['world'], period=progress['period'])
            else:
                if 'construction' in spec.data:
                    from .construction_report import buildConstructionReport as buildReport
                else:
                    from .report import buildReport
                result = {'report': buildReport(runner)}
        print(json.dumps(result, indent=2))
        return 0
    except PlanningRequired as error:
        print(json.dumps({'status':'awaiting_llm', 'message':str(error)}, indent=2))
        return 0
    except (ValueError, OSError, RuntimeError) as error:
        parser.exit(2, f'Error: {error}\n')


if __name__ == '__main__': raise SystemExit(main())
