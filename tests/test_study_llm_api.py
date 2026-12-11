"""Offline API contracts and real submission validation; no scientific evidence."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from lstdt.io import atomic_write_json, read_json, sha256
from lstdt.studies.llm import freezePacket, verifySubmissions
from lstdt.studies.llm_api import ChatCompletionClient, buildMessages, parseCompletion, performLlmStep
from lstdt.studies.construction_runner import ConstructionStudyRunner
from lstdt.studies.spec import StudySpec

root_dir = Path(__file__).resolve().parents[1]


class FakeClient:
    def __init__(self, answer):
        self.answer = answer
        self.config = {'model': 'ENGINEERING_FIXTURE_NOT_SCIENTIFIC', 'endpoint': 'http://localhost/v1/chat/completions'}
        self.calls = 0

    def complete(self, messages):
        self.calls += 1
        return {'model': self.config['model'], 'usage': {'total_tokens': 10}, 'choices': [
            {'finish_reason': 'stop', 'message': {'content': json.dumps(self.answer)}}]}


class StudyLlmApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary_dir = tempfile.TemporaryDirectory(prefix='lstdt-api-test-')
        self.addCleanup(self.temporary_dir.cleanup)
        self.output = Path(self.temporary_dir.name)
        self.runner = object.__new__(ConstructionStudyRunner)
        self.runner.output = self.output
        self.runner.settings = StudySpec.load(root_dir/'configs/studies/case_d.json', root_dir).data
        self.runner.bundle = {'networks': {}}
        self.runner.verifyFrozen = lambda: verifySubmissions(self.runner)
        self.folder = self.output/'llm'/'w1_p1_fixed'; self.folder.mkdir(parents=True)
        self.evidence = {'review': 'w1_p1_fixed', 'observations': [],
                         'model': self.runner.settings['construction']['model']}
        self.pending = {'review': 'w1_p1_fixed', 'phase': 'proposal',
                        'sha256': freezePacket(self.folder/'evidence.json', self.evidence)}
        atomic_write_json(self.output/'awaiting_llm.json', self.pending)

    def proposal(self):
        return {'analysis': 'Engineering fixture only: test a different work window.', 'options': [
            {'id': 'resources', 'plan': dict(self.runner.settings['construction']['normal_plan'], windows=[[1800,2700,True]]),
             'rationale': 'Test submission validation, not a scientific recommendation.'}]}

    def selectionPending(self):
        proposal = self.folder/'proposal.json'
        atomic_write_json(proposal, {'options': []})
        forecast = {'options': [{'id': 'hold', 'feasible': True}, {'id': 'bad', 'feasible': False}],
                    'proposal_sha256': sha256(proposal), 'job_hashes': {}}
        self.pending.update(phase='selection', sha256=freezePacket(self.folder/'forecast.json', forecast))
        atomic_write_json(self.output/'awaiting_llm.json', self.pending)

    def testProposalAcceptedAndNeverCalledTwice(self):
        client = FakeClient(self.proposal())
        performLlmStep(self.runner, client)
        self.assertEqual(read_json(self.folder/'proposal.json')['author'], 'api:' + client.config['model'])
        self.assertEqual(performLlmStep(self.runner, client)['status'], 'already_submitted')
        self.assertEqual(client.calls, 1)
        verifySubmissions(self.runner)

    def testSelectionUsesModelNotRecommendation(self):
        self.selectionPending()
        client = FakeClient({'selected': 'hold', 'rationale': 'No feasible beneficial investment in this fixture.'})
        performLlmStep(self.runner, client)
        self.assertEqual(read_json(self.folder/'selection.json')['selected'], 'hold')
        verifySubmissions(self.runner)

    def testRejectsUnknownAndInfeasibleSelection(self):
        self.selectionPending()
        for selected in ['unknown', 'bad']:
            with self.assertRaises(ValueError):
                performLlmStep(self.runner, FakeClient({'selected': selected, 'rationale': 'Fixture'}))
            self.assertFalse((self.folder/'selection.json').exists())

    def testBadResourcePlanLeavesReviewPending(self):
        answer = self.proposal(); answer['options'][0]['plan']['crews'] = 999
        with self.assertRaises(ValueError):performLlmStep(self.runner, FakeClient(answer))
        self.assertFalse((self.folder/'accepted.json').exists())
        self.assertTrue((self.output/'awaiting_llm.json').exists())
        self.assertTrue(list((self.folder/'api').glob('*/response.json')))

    def testPreviewMakesNoCall(self):
        client = FakeClient(self.proposal())
        result = performLlmStep(self.runner, client, preview=True)
        self.assertFalse(result['api_called']); self.assertEqual(client.calls, 0)
        self.assertFalse((self.folder/'accepted.json').exists())

    def testStaleEvidenceRejectedBeforeCall(self):
        atomic_write_json(self.folder/'evidence.json', {'changed': True})
        client = FakeClient(self.proposal())
        with self.assertRaises(ValueError):performLlmStep(self.runner, client)
        self.assertEqual(client.calls, 0)

    def testOnlyPastObservationsAreSent(self):
        atomic_write_json(self.output/'worlds.json', {'secret_future': 'DO_NOT_SEND'})
        atomic_write_json(self.output/'observed.json', {'requests': [{'due': 3, 'od': 1}]})
        self.evidence['observations'] = [{'path': 'observed.json', 'sha256': sha256(self.output/'observed.json')}]
        atomic_write_json(self.folder/'evidence.json', self.evidence)
        self.pending['sha256'] = sha256(self.folder/'evidence.json')
        messages = buildMessages(self.runner, self.pending)
        self.assertIn('"due": 3', messages[1]['content'])
        self.assertNotIn('DO_NOT_SEND', json.dumps(messages))
        atomic_write_json(self.output/'observed.json', {})
        with self.assertRaises(ValueError):buildMessages(self.runner, self.pending)

    def testAuditTamperingDetected(self):
        performLlmStep(self.runner, FakeClient(self.proposal()))
        response_path = next((self.folder/'api').glob('*/response.json'))
        atomic_write_json(response_path, {})
        with self.assertRaises(ValueError):verifySubmissions(self.runner)

    def testProviderChangeRejected(self):
        client = FakeClient(self.proposal()); performLlmStep(self.runner, client)
        self.selectionPending(); client.config['model'] = 'different_model'
        with self.assertRaises(ValueError):performLlmStep(self.runner, client)

    def testTruncatedRefusedAndNonfiniteResponsesRejected(self):
        response = FakeClient({}).complete([])
        for finish in ['length', 'content_filter', 'tool_calls']:
            bad = copy.deepcopy(response); bad['choices'][0]['finish_reason'] = finish
            with self.assertRaises(ValueError):parseCompletion(bad)
        response['choices'][0]['message']['content'] = '{"value": NaN}'
        with self.assertRaises(ValueError):parseCompletion(response)

    def testLaneProposalCompilesAndPassesRealAdmission(self):
        from lstdt.studies.runner import StudyRunner
        from lstdt.studies.llm import requireProposal, PlanningRequired
        spec = StudySpec.load(root_dir/'configs/studies/case_c.engineering.json', root_dir)
        runner = StudyRunner(spec, self.output/'network_run'); runner.prepare(); runner.verifyFrozen()
        with self.assertRaises(PlanningRequired):
            requireProposal(runner, 'engineering_lane', {'state': 'basic', 'spent': 0, 'remaining': 3, 'observations': []})
        answer = {'analysis': 'Compiler test fixture, not scientific planning.', 'designs': [{
            'id': 'api_lane', 'geometry_id': 'api_lane', 'rationale': 'Test usable second lane.',
            'lane_counts': {'258738962#0': 2}, 'cost': 12, 'construction_periods': 1,
            'affected_edges': ['258738962#0'], 'speed_factor': .7}]}
        performLlmStep(runner, FakeClient(answer))
        runner.verifyFrozen()
        self.assertIn('api_lane', runner.bundle['networks'])
        self.assertTrue((runner.output/'assets/networks/api_lane/fixed.net.xml').exists())

    def testHttpAuthenticationBoundedRequestAndParsing(self):
        config = {'endpoint': 'https://example.com/v1/chat/completions', 'model': 'fixture', 'api_key_env': 'TEST_LSTDT_KEY'}
        client = ChatCompletionClient(config)
        with patch.dict('os.environ', {}, clear=True):
            with self.assertRaises(ValueError):client.complete([])
        with patch.dict('os.environ', {'TEST_LSTDT_KEY': 'secret'}), patch('lstdt.studies.llm_api.build_opener') as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = b'{"choices": []}'
            self.assertEqual(client.complete([]), {'choices': []})
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.get_header('Authorization'), 'Bearer secret')
            self.assertNotIn('secret', request.data.decode())
            opener.return_value.open.side_effect = HTTPError(config['endpoint'], 401, 'secret', {}, None)
            with self.assertRaisesRegex(RuntimeError, 'LLM HTTP failure 401'):client.complete([])
        for endpoint in ['http://remote.test/v1', 'https://user:password@example.com/v1', 'https://example.com/?key=secret']:
            with self.assertRaises(ValueError):ChatCompletionClient(dict(config, endpoint=endpoint))


if __name__ == '__main__':unittest.main()
