#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Tests for the Demo input node, the SystemOneAgent (laya policy) and the
Ntfy action node, including the Demo -> SystemOneAgent -> Ntfy chain."""
import json
import os
import random
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

# Mock GUI / heavy dependencies before importing the nodes
sys.modules['dearpygui'] = MagicMock()
sys.modules['dearpygui.dearpygui'] = MagicMock()
sys.modules['cv2'] = MagicMock()
sys.modules['numpy'] = MagicMock()
sys.modules['node_editor'] = MagicMock()
sys.modules['node_editor.util'] = MagicMock()

from node.InputNode import node_demo  # noqa: E402
from node.AgentNode import node_system_one_agent as agent_mod  # noqa: E402
from node.ActionNode import node_ntfy  # noqa: E402


# ----------------------------------------------------------------------
# Demo node
# ----------------------------------------------------------------------

class TestDemoGenerateSample:
    def test_value_within_randomness_and_under_variable_name(self):
        rng = random.Random(42)
        for _ in range(50):
            sample = node_demo.generate_sample('temp1_celsius', 12, 5, rng, timestamp=1.0)
            assert 7 <= sample['temp1_celsius'] <= 17
            assert sample['value'] == sample['temp1_celsius']
            assert sample['variable'] == 'temp1_celsius'
            assert sample['base'] == 12.0
            assert sample['timestamp'] == 1.0

    def test_zero_randomness_is_exact(self):
        sample = node_demo.generate_sample('x', 12, 0, random.Random(1))
        assert sample['x'] == 12.0

    def test_blank_name_and_bad_values_fallback(self):
        sample = node_demo.generate_sample('  ', 'abc', 'oops', random.Random(1))
        assert sample['variable'] == node_demo.DEFAULT_VARIABLE_NAME
        assert sample['value'] == float(node_demo.DEFAULT_VALUE)


class TestDemoNodePeriod:
    def _node(self, period):
        node = node_demo.Node()
        node.tag_node_name = '1:Demo'
        node._read_controls = lambda: (period, 0.0, 'temp1_celsius', 12)
        return node

    def test_emits_once_per_period(self):
        node = self._node(1.0)
        with patch.object(node_demo.time, 'time', side_effect=[100.0, 100.5, 101.2]):
            first = node.update(1, [], {}, {}, {})['json']
            second = node.update(1, [], {}, {}, {})['json']
            third = node.update(1, [], {}, {}, {})['json']
        assert first['timestamp'] == 100.0
        assert second is first
        assert third['timestamp'] == 101.2


# ----------------------------------------------------------------------
# SystemOneAgent (laya System One decision model, fake predict)
# ----------------------------------------------------------------------

def _agent():
    agent = agent_mod.Node()
    agent.tag_node_name = '2:SystemOneAgent'
    for name in ('policy', 'checkpoint', 'threshold', 'cooldown', 'summary',
                 'status', 'load_btn', 'json_input', 'tools'):
        setattr(agent, f'_tag_{name}', f'2:SystemOneAgent:{name}')
    return agent


def _wait_for(predicate, timeout=2.0):
    import time as _time
    deadline = _time.time() + timeout
    while not predicate() and _time.time() < deadline:
        _time.sleep(0.01)
    assert predicate()


class FakeLaya:
    """Stands in for a loaded laya agent: same ``predict(state, questions)`` contract."""

    def __init__(self, role_probs=None, priority='default', severity_probs=None):
        self.role_probs = role_probs or {}
        self.priority = priority
        self.severity_probs = severity_probs or {'0': 0.7, '1': 0.2, '2': 0.1, '3': 0.0}
        self.calls = []

    def predict(self, state, questions):
        self.calls.append((state, questions))
        answers = {}
        for qid, q in questions.items():
            if q['type'] == 'noul':
                p = self.role_probs.get(qid[len(agent_mod.QID_ROLE_PREFIX):], 0.1)
                answers[qid] = {'type': 'noul', 'noul': p, 'confidence': max(p, 1 - p),
                                'answer_confidence': max(p, 1 - p), 'action': {}}
            elif q['type'] == 'choice':
                probs = {k: 0.05 for k in q['criteria']}
                probs[self.priority] = 0.85
                answers[qid] = {'type': 'choice', 'choice': self.priority, 'probabilities': probs,
                                'confidence': 0.8, 'answer_confidence': 0.8, 'action': {}}
            else:
                score = sum(int(k) * v for k, v in self.severity_probs.items())
                answers[qid] = {'type': 'score', 'score': round(score, 4),
                                'legend': {str(i): c for i, c in enumerate(q['criteria'])},
                                'probabilities': self.severity_probs,
                                'confidence': 0.6, 'answer_confidence': 0.6, 'action': {}}
        return {'model': 'laya-rl-agent', 'answers': answers, 'usage': {'truncated': False}}


def _load_fake(agent, fake):
    with patch.object(agent_mod, 'load_model', lambda checkpoint: fake):
        agent._cb_load_policy()
        agent._thread.join(timeout=2)


class TestNoRulesNoLLM:
    def test_source_has_no_rules_prompts_or_cloud(self):
        source = open(agent_mod.__file__, encoding='utf-8').read()
        for forbidden in ('LAYA_RULES', 'AutoModelForCausalLM', 'chat/completions',
                          'node_ambiance_agent', 'persona', 'api_key', 'Server URL'):
            assert forbidden not in source, forbidden
        assert "'min':" not in source and "'max':" not in source


class TestState:
    def test_values_previous_change_and_summary(self):
        aggregated = {
            'input_0': {'temp1_celsius': 17, 'variable': 'temp1_celsius', 'value': 17,
                        'base': 12, 'timestamp': 1.0},
            'input_1': {'noise_db': 92, 'label': 'street'},
        }
        state, values, problems = agent_mod.build_state(aggregated, {'temp1_celsius': 12.0})
        assert problems == []
        assert values == {'temp1_celsius': 17.0, 'noise_db': 92.0}
        assert state['readings']['temp1_celsius'] == {
            'value': 17.0, 'previous': 12.0, 'change': 5.0, 'trend': 'rising'}
        assert state['readings']['noise_db'] == {'value': 92.0}
        assert 'temp1_celsius = 17 (previous 12, change +5)' in state['summary']
        assert state['inputs'] is aggregated

    def test_unreadable_inputs_reported(self):
        state, values, problems = agent_mod.build_state(
            {'input_0': {'text': 'hello', 'timestamp': 3.0}, 'input_1': 'junk'}, {})
        assert values == {}
        assert problems == ['input_0: no numeric variable', 'input_1: not a JSON object']

    def test_fingerprint_ignores_timestamp(self):
        a = agent_mod.extract_values({'i': {'t': 12, 'timestamp': 1}})
        b = agent_mod.extract_values({'i': {'t': 12, 'timestamp': 2}})
        c = agent_mod.extract_values({'i': {'t': 13, 'timestamp': 2}})
        assert agent_mod.values_fingerprint(a) == agent_mod.values_fingerprint(b)
        assert agent_mod.values_fingerprint(a) != agent_mod.values_fingerprint(c)


class TestQuestions:
    def test_questions_follow_wired_roles(self):
        tools = [{'tool_name': 'Ntfy', 'role': 'Pompiers '}, {'tool_name': 'Ntfy', 'role': 'mairie'},
                 {'tool_name': 'Ntfy', 'role': 'mairie'}, {'tool_name': 'Text2Speech'}, 'junk']
        questions, roles = agent_mod.build_questions(tools)
        assert roles == ['pompiers', 'mairie', 'Text2Speech']
        assert set(questions) == {'notify_pompiers', 'notify_mairie', 'notify_Text2Speech',
                                  'priority', 'severity'}
        q = questions['notify_pompiers']
        assert q['type'] == 'noul' and 'pompiers' in q['instructions']
        assert set(q['criteria']) == {'true', 'false'}
        assert questions['priority']['type'] == 'choice'
        assert list(questions['priority']['criteria']) == ['low', 'default', 'high', 'urgent']
        assert questions['severity']['type'] == 'score'
        assert len(questions['severity']['criteria']) == 4
        text = json.dumps(questions).lower()
        for domain in ('temperature', 'decibel', 'pollution', 'lux', 'air quality'):
            assert domain not in text

    def test_no_wired_action_gives_no_role(self):
        questions, roles = agent_mod.build_questions([])
        assert roles == [] and set(questions) == {'priority', 'severity'}


class TestDecide:
    def _run(self, probs, threshold, priority='high'):
        fake = FakeLaya(role_probs=probs, priority=priority)
        questions, roles = agent_mod.build_questions(
            [{'tool_name': 'Ntfy', 'role': r} for r in probs])
        result = fake.predict({'summary': 'x'}, questions)
        return agent_mod.decide(result, roles, {'temp1_celsius': 70.0}, threshold, 'laya')

    def test_threshold_gates_roles(self):
        out = self._run({'pompiers': 0.81, 'mairie': 0.49}, 0.5)
        assert set(out['actions']) == {'pompiers'}
        assert out['BOOL'] is True and out['decision']['notify'] is True
        assert out['decision']['roles'] == {'pompiers': 0.81, 'mairie': 0.49}
        assert out['actions']['pompiers']['type'] == 'high'
        assert out['actions']['pompiers']['message'].startswith('temp1_celsius=70 | P=0.81')
        assert out['agent'] == {'type': 'SystemOneAgent', 'policy': 'laya', 'checkpoint': 'laya'}

    def test_nothing_above_threshold_sends_nothing(self):
        out = self._run({'pompiers': 0.3, 'mairie': 0.2}, 0.5)
        assert out['actions'] == {} and out['BOOL'] is False
        assert out['decision']['notify'] is False
        assert out['decision']['priority'] == 'high'  # still reported

    def test_priority_is_choice_argmax(self):
        out = self._run({'police': 0.9}, 0.5, priority='urgent')
        assert out['actions']['police']['type'] == 'urgent'
        assert out['decision']['priority_probabilities']['urgent'] == 0.85
        assert abs(out['decision']['severity'] - 0.4) < 1e-6

    def test_malformed_result_raises(self):
        with pytest.raises(ValueError):
            agent_mod.decide({'answers': {}}, ['pompiers'], {}, 0.5, 'laya')
        with pytest.raises(ValueError):
            agent_mod.decide({'answers': {'priority': {'type': 'choice', 'choice': 'weird'}}},
                             [], {}, 0.5, 'laya')
        with pytest.raises(ValueError):
            agent_mod.decide('not a dict', [], {}, 0.5, 'laya')


class TestLoad:
    def test_missing_package_shows_install_hint(self):
        agent = _agent()
        statuses = []
        agent._set_status = statuses.append
        with patch.dict(sys.modules, {'laya': None}):
            agent._cb_load_policy()
            agent._thread.join(timeout=2)
        agent.update(2, [], {}, {}, {})
        assert agent._loaded is False
        assert any('pip install laya' in s for s in statuses)
        assert agent._load_label() == 'Load laya'

    def test_use_tf_env_set_before_import(self):
        with patch.dict(os.environ, {}, clear=False), \
                patch.dict(sys.modules, {'laya': MagicMock()}):
            os.environ.pop('USE_TF', None)
            agent_mod._import_laya()
            assert os.environ['USE_TF'] == '0'

    def test_load_model_caches_per_checkpoint(self):
        fake_laya = MagicMock()
        fake_laya.load.side_effect = lambda name: ('model', name)
        agent_mod._MODEL_CACHE.clear()
        with patch.dict(sys.modules, {'laya': fake_laya}):
            assert agent_mod.load_model('laya-typed-decisions') == ('model', 'laya-typed-decisions')
            assert agent_mod.load_model('laya-typed-decisions') == ('model', 'laya-typed-decisions')
            assert agent_mod.load_model('laya-multilingual') == ('model', 'laya-multilingual')
        assert fake_laya.load.call_args_list == [(('laya-typed-decisions',),), (('laya-multilingual',),)]
        agent_mod._MODEL_CACHE.clear()
        with pytest.raises(ValueError):
            agent_mod.load_model('gpt-4')

    def test_load_failure_reported_and_button_reset(self):
        agent = _agent()
        statuses = []
        agent._set_status = statuses.append
        with patch.object(agent_mod, 'load_model', side_effect=OSError('no network')):
            agent._cb_load_policy()
            agent._thread.join(timeout=2)
        agent.update(2, [], {}, {}, {})
        assert agent._loaded is False
        assert any('Load failed' in s and 'no network' in s for s in statuses)
        assert agent._load_label() == 'Load laya'

    def test_gating_by_load_then_unload(self):
        agent = _agent()
        fake = FakeLaya({'pompiers': 0.9})
        links = [('1:Demo:JSON:Output01', '2:SystemOneAgent:JSON:Input00')]
        assert agent.update(2, links, {}, {'1:Demo': {'t': 70}}, {})['json'] == {}
        assert fake.calls == [] and agent._load_label() == 'Load laya'
        _load_fake(agent, fake)
        agent.update(2, links, {}, {'1:Demo': {'t': 70}}, {})
        assert agent._loaded is True and agent._load_label() == 'Unload laya'
        agent._cb_load_policy()
        assert agent._loaded is False and agent._last_output == {}

    def test_loaded_state_persisted(self):
        agent = _agent()
        _load_fake(agent, FakeLaya())
        agent.update(2, [], {}, {}, {})
        settings = agent.get_setting_dict(2)
        assert settings['policy_loaded'] is True and settings['policy'] == 'laya'
        assert settings['checkpoint'] == 'laya'
        fresh = _agent()
        with patch.object(agent_mod, 'load_model', lambda checkpoint: FakeLaya()):
            fresh.set_setting_dict(2, {'policy_loaded': True, 'policy': 'laya',
                                       'checkpoint': 'laya-multilingual', 'num_inputs': 3})
            fresh._thread.join(timeout=2)
        assert fresh._loading is True and fresh.num_inputs == 3
        assert fresh._checkpoint == 'laya-multilingual'


class TestInference:
    def _results(self, agent, ntfy_roles, payload):
        class Results(dict):
            pass
        ntfys = {}
        for i, role in enumerate(ntfy_roles, start=10):
            n = node_ntfy.Node()
            n.tag_node_name = f'{i}:Ntfy'
            n._tag_role = f'{i}:Ntfy:RoleValue'
            n._get_widget = (lambda tag, fallback, _r=role, _t=n._tag_role:
                             _r if tag == _t else fallback)
            ntfys[f'{i}:Ntfy'] = n
        results = Results()
        results._node_instances = dict(ntfys, **{'2:SystemOneAgent': agent})
        results._node_link_list = [['2:SystemOneAgent:JSON:Output01', f'{k}:JSON:Input01']
                                   for k in ntfys]
        results['1:Demo'] = payload
        return results

    def _cycle(self, agent, results):
        links = [('1:Demo:JSON:Output01', '2:SystemOneAgent:JSON:Input00')]
        agent.update(2, links, {}, results, {})
        if agent._thread is not None:
            agent._thread.join(timeout=2)
        return agent.update(2, links, {}, results, {})['json']

    def test_skips_inference_when_inputs_unchanged(self):
        agent = _agent()
        fake = FakeLaya({'mairie': 0.7})
        _load_fake(agent, fake)
        agent._read_cooldown = lambda: 0
        out = self._cycle(agent, self._results(agent, ['mairie'], {'t': 12, 'timestamp': 1}))
        assert out['BOOL'] is True and len(fake.calls) == 1
        self._cycle(agent, self._results(agent, ['mairie'], {'t': 12, 'timestamp': 2}))
        assert len(fake.calls) == 1
        self._cycle(agent, self._results(agent, ['mairie'], {'t': 17, 'timestamp': 3}))
        assert len(fake.calls) == 2
        state, questions = fake.calls[1]
        assert state['readings']['t'] == {'value': 17.0, 'previous': 12.0, 'change': 5.0,
                                          'trend': 'rising'}
        assert set(questions) == {'notify_mairie', 'priority', 'severity'}

    def test_predict_exception_shows_status_no_crash(self):
        agent = _agent()
        fake = FakeLaya()
        fake.predict = MagicMock(side_effect=RuntimeError('CUDA out of memory'))
        statuses = []
        agent._set_status = statuses.append
        _load_fake(agent, fake)
        out = self._cycle(agent, self._results(agent, ['police'], {'t': 1}))
        assert out == {}
        assert any('predict failed' in s and 'CUDA out of memory' in s for s in statuses)
        assert agent._state == 'COOLDOWN'

    def test_malformed_answer_shows_status(self):
        agent = _agent()
        fake = FakeLaya()
        fake.predict = MagicMock(return_value={'answers': {'priority': {'type': 'choice'}}})
        statuses = []
        agent._set_status = statuses.append
        _load_fake(agent, fake)
        assert self._cycle(agent, self._results(agent, ['police'], {'t': 1})) == {}
        assert any('malformed answer' in s for s in statuses)

    def test_without_wired_action_no_predict(self):
        agent = _agent()
        fake = FakeLaya()
        _load_fake(agent, fake)
        assert self._cycle(agent, self._results(agent, [], {'t': 1})) == {}
        assert fake.calls == []


# ----------------------------------------------------------------------
# Ntfy node
# ----------------------------------------------------------------------

class TestNtfyBuildRequest:
    def test_headers_and_body(self):
        url, headers, body = node_ntfy.build_request(
            'https://ntfy.sh/demo',
            {'type': 'high', 'title': 'temp', 'message': 'hot', 'tags': ['warning']})
        assert url == 'https://ntfy.sh/demo'
        assert headers == {'Priority': 'high', 'Title': 'temp', 'Tags': 'warning'}
        assert body == b'hot'

    def test_unknown_type_falls_back_to_node_default(self):
        _, headers, _ = node_ntfy.build_request(
            'https://ntfy.sh/demo', {'type': 'weird', 'message': 'm'},
            default_type='urgent', default_title='T')
        assert headers['Priority'] == 'urgent'
        assert headers['Title'] == 'T'

    @pytest.mark.parametrize('action', [
        {'enabled': False, 'message': 'm'},
        {'message': ''},
        {},
        None,
    ])
    def test_nothing_to_send(self, action):
        assert node_ntfy.build_request('https://ntfy.sh/demo', action) is None

    def test_missing_url(self):
        assert node_ntfy.build_request('', {'message': 'm'}) is None

    def test_normalize_type_aliases(self):
        assert node_ntfy.normalize_type('WARNING') == 'high'
        assert node_ntfy.normalize_type('critical') == 'urgent'
        assert node_ntfy.normalize_type(5) == 'urgent'
        assert node_ntfy.normalize_type(None, 'low') == 'low'


class TestNtfyNodeSend:
    def _node(self):
        node = node_ntfy.Node()
        node.tag_node_name = '3:Ntfy'
        node._get_widget = lambda tag, fallback: fallback
        return node

    def test_identical_action_sent_once(self):
        node = self._node()
        action = {'enabled': True, 'type': 'high', 'message': 'hot'}
        with patch.object(node_ntfy.threading, 'Thread') as thread:
            assert node.send(action) is True
            assert node.send(dict(action)) is False
            assert node.send({'enabled': True, 'type': 'high', 'message': 'hotter'}) is True
        assert thread.call_count == 2

    def test_role_selects_its_own_action(self):
        node = self._node()
        super_json = {'actions': {'pompiers': {'message': 'feu'},
                                  'Ntfy': {'message': 'generic'}}}
        assert node._extract_action(super_json)['message'] == 'generic'
        node._get_widget = lambda tag, fallback: 'pompiers' if tag == node._tag_role else fallback
        node._tag_role = '3:Ntfy:RoleValue'
        assert node._extract_action(super_json)['message'] == 'feu'
        node._get_widget = lambda tag, fallback: 'police' if tag == node._tag_role else fallback
        assert node._extract_action(super_json) == {}

    def test_bool_trigger_fires_on_rising_edge_only(self):
        node = self._node()
        assert node._extract_action({'BOOL': True})['enabled'] is True
        assert node._extract_action({'BOOL': True}) == {}
        assert node._extract_action({'BOOL': False}) == {}
        assert node._extract_action({'BOOL': True}) != {}



# ----------------------------------------------------------------------
# Demo -> SystemOneAgent (fake laya) -> Ntfy
# ----------------------------------------------------------------------

class TestChain:
    def test_demo_to_agent_to_ntfy(self):
        demo = node_demo.Node()
        demo.tag_node_name = '1:Demo'
        demo._read_controls = lambda: (1.0, 0.0, 'temp1_celsius', 70)

        agent = _agent()
        agent._read_cooldown = lambda: 1
        ntfy = node_ntfy.Node()
        ntfy.tag_node_name = '3:Ntfy'
        ntfy._tag_role = '3:Ntfy:RoleValue'
        ntfy._get_widget = lambda tag, fallback: 'pompiers' if tag == ntfy._tag_role else fallback

        class Results(dict):
            pass

        links_agent = [('1:Demo:JSON:Output01', '2:SystemOneAgent:JSON:Input00')]
        links_ntfy = [('2:SystemOneAgent:JSON:Output01', '3:Ntfy:JSON:Input01')]
        instances = {'1:Demo': demo, '2:SystemOneAgent': agent, '3:Ntfy': ntfy}
        fake = FakeLaya({'pompiers': 0.92}, priority='urgent')

        def step(now):
            results = Results()
            results._node_instances = instances
            results._node_link_list = [list(l) for l in links_agent + links_ntfy]
            with patch.object(node_demo.time, 'time', return_value=now):
                results['1:Demo'] = demo.update(1, [], {}, results, {})['json']
            results['2:SystemOneAgent'] = agent.update(2, links_agent, {}, results, {})['json']
            return ntfy.update(3, links_ntfy, {}, results, {})['json']

        with patch.object(node_ntfy, '_post_worker') as post_worker:
            assert step(0.0) == {'enabled': False}   # not loaded: agent silent
            _load_fake(agent, fake)
            step(1.0)                                 # load acknowledged, predict started
            agent._thread.join(timeout=2)
            out = step(1.1)                           # answers consumed, dispatched
            _wait_for(lambda: post_worker.call_count == 1)

        state, questions = fake.calls[0]
        assert state['readings']['temp1_celsius']['value'] == 70.0
        assert 'notify_pompiers' in questions
        assert out['sent'] is True and out['type'] == 'urgent'
        url, headers, body, _ = post_worker.call_args[0]
        assert headers['Priority'] == 'urgent'
        assert 'temp1_celsius=70' in body.decode('utf-8') and 'P=0.92' in body.decode('utf-8')
