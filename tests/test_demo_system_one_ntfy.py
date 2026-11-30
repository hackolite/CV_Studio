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
# SystemOneAgent (local LLM persona, no rules)
# ----------------------------------------------------------------------

def _agent():
    agent = agent_mod.Node()
    agent.tag_node_name = '2:SystemOneAgent'
    for name in ('policy', 'cooldown', 'backend', 'model', 'server', 'summary',
                 'status', 'load_btn', 'json_input', 'tools'):
        setattr(agent, f'_tag_{name}', f'2:SystemOneAgent:{name}')
    return agent


def _wait_for(predicate, timeout=2.0):
    import time as _time
    deadline = _time.time() + timeout
    while not predicate() and _time.time() < deadline:
        _time.sleep(0.01)
    assert predicate()


class TestLayaPrompt:
    def test_no_cloud_provider_and_no_hardcoded_thresholds(self):
        source = open(agent_mod.__file__, encoding='utf-8').read()
        assert 'LAYA_RULES' not in source
        assert 'node_ambiance_agent' not in source
        assert 'api_key' not in source.lower().replace('apikey', '')
        assert "'min':" not in source and "'max':" not in source

    def test_messages_carry_sensor_data_and_action_keys(self):
        tools = [
            {'tool_name': 'Ntfy', 'role': 'pompiers', 'description': 'push'},
            {'tool_name': 'Ntfy', 'role': 'police', 'description': 'push'},
            {'tool_name': 'Text2Speech', 'description': 'speak'},
        ]
        data = {'input_0': {'temp1_celsius': 70.0}, 'input_1': {'noise_db': 92}}
        messages = agent_mod.build_messages('laya', data, tools)
        assert messages[0]['role'] == 'system'
        assert 'laya' in messages[0]['content']
        user = json.loads(messages[1]['content'])
        assert user['sensor_data'] == data
        assert [a['key'] for a in user['available_actions']] == ['pompiers', 'police', 'Text2Speech']
        assert set(user['response_schema']['actions']) == {'pompiers', 'police', 'Text2Speech'}
        assert 'Use ONLY these action keys: pompiers, police, Text2Speech' in user['instruction']

    def test_messages_without_wired_actions_ask_for_roles(self):
        user = json.loads(agent_mod.build_messages('laya', {'input_0': {'pm10': 85}}, [])[1]['content'])
        assert user['available_actions'] == []
        assert 'pompiers, police, samu, mairie' in user['instruction']
        assert '<action_key>' in user['response_schema']['actions']

    def test_plain_prompt_without_chat_template(self):
        tokenizer = MagicMock()
        tokenizer.chat_template = None
        prompt = agent_mod._messages_to_prompt(tokenizer, [
            {'role': 'system', 'content': 'persona'}, {'role': 'user', 'content': 'data'}])
        assert prompt.startswith('SYSTEM: persona\nUSER: data')
        assert prompt.endswith('ASSISTANT:')


class TestLayaResponseParsing:
    def test_normalises_actions_and_bool(self):
        raw = json.dumps({
            'agent': {'type': 'whatever', 'policy': 'laya'},
            'description': 'fire likely',
            'decision': {'assessment': '70 °C indoors'},
            'actions': {
                'pompiers': {'enabled': True, 'type': 'urgent', 'title': 'Feu', 'message': 'Départ de feu'},
                'police': {'enabled': False, 'type': 'low', 'message': 'ignore me'},
                'mairie': {'type': 'weird', 'message': 'odd type'},
                'junk': 'not a dict',
            },
        })
        out = agent_mod.parse_response('Sure! ```json\n' + raw + '\n``` done')
        assert out['agent'] == {'type': 'SystemOneAgent', 'policy': 'laya'}
        assert set(out['actions']) == {'pompiers', 'mairie'}
        assert out['actions']['mairie']['type'] == 'default'
        assert out['decision']['rationale'] == 'fire likely'
        assert out['decision']['notify'] is True
        assert out['BOOL'] is True

    def test_silence(self):
        out = agent_mod.parse_response(
            '{"decision": {"assessment": "nominal", "notify": true}, "actions": {}}')
        assert out['actions'] == {}
        assert out['decision']['notify'] is False
        assert out['BOOL'] is False

    def test_garbage_returns_none(self):
        assert agent_mod.parse_response('no json here') is None
        assert agent_mod.parse_response('[1, 2]') is None


class TestSystemOneAgentLoadButton:
    def test_load_runs_loader_then_toggle(self):
        agent = _agent()
        links = [('1:Demo:JSON:Output01', '2:SystemOneAgent:JSON:Input00')]
        loaded = []

        def fake_loader(q, backend, model, server):
            loaded.append((backend, model, server))
            q.put({'loaded': True})

        with patch.object(agent_mod, '_load_worker', fake_loader), \
                patch.object(agent_mod, 'dpg_get_value', side_effect=lambda t: {
                    agent._tag_backend: agent_mod.BACKEND_LOCAL,
                    agent._tag_model: '/models/laya', agent._tag_policy: 'laya'}.get(t, '')):
            assert agent.update(2, links, {}, {'1:Demo': {'t': 12}}, {})['json'] == {}
            assert agent._loaded is False and agent._load_label() == 'Load laya'

            agent._cb_load_policy()
            agent._thread.join(timeout=2)
            assert loaded == [(agent_mod.BACKEND_LOCAL, '/models/laya', agent_mod.DEFAULT_SERVER_URL)]
            with patch.object(agent_mod, '_infer_worker', lambda *a: None):
                agent.update(2, links, {}, {'1:Demo': {'t': 12}}, {})
            assert agent._loaded is True and agent._load_label() == 'Unload laya'

            agent._cb_load_policy()
            assert agent._loaded is False

    def test_load_failure_reported(self):
        agent = _agent()
        statuses = []
        agent._set_status = statuses.append

        def failing_loader(q, backend, model, server):
            q.put({'error': 'OSError: no such model'})

        with patch.object(agent_mod, '_load_worker', failing_loader):
            agent._cb_load_policy()
            agent._thread.join(timeout=2)
            agent.update(2, [], {}, {}, {})
        assert agent._loaded is False
        assert any('Load failed' in s and 'no such model' in s for s in statuses)

    def test_loaded_state_persisted(self):
        agent = _agent()
        with patch.object(agent_mod, '_load_worker', lambda q, *a: q.put({'loaded': True})):
            agent._cb_load_policy()
            agent._thread.join(timeout=2)
            agent.update(2, [], {}, {}, {})
            settings = agent.get_setting_dict(2)
            assert settings['policy_loaded'] is True and settings['policy'] == 'laya'
            fresh = _agent()
            fresh.set_setting_dict(2, {'policy_loaded': True, 'policy': 'laya', 'num_inputs': 2})
            fresh._thread.join(timeout=2)
        assert fresh._loading is True and fresh.num_inputs == 2


class TestDescribeActions:
    def test_keys_prefer_role(self):
        described = agent_mod.describe_actions([
            {'tool_name': 'Ntfy', 'role': 'Pompiers '},
            {'tool_name': 'Buzzer'},
            'junk',
        ])
        assert [(d['key'], d['tool'], d['role']) for d in described] == [
            ('pompiers', 'Ntfy', 'pompiers'), ('Buzzer', 'Buzzer', None)]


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
# Demo -> SystemOneAgent (fake local model) -> Ntfy
# ----------------------------------------------------------------------

class TestChain:
    def test_demo_to_agent_to_ntfy_with_fake_local_model(self):
        demo = node_demo.Node()
        demo.tag_node_name = '1:Demo'
        demo._read_controls = lambda: (1.0, 0.0, 'temp1_celsius', 70)

        agent = _agent()
        ntfy = node_ntfy.Node()
        ntfy.tag_node_name = '3:Ntfy'
        ntfy._tag_role = '3:Ntfy:RoleValue'
        ntfy._get_widget = lambda tag, fallback: 'pompiers' if tag == ntfy._tag_role else fallback

        class Results(dict):
            pass

        links_agent = [('1:Demo:JSON:Output01', '2:SystemOneAgent:JSON:Input00')]
        links_ntfy = [('2:SystemOneAgent:JSON:Output01', '3:Ntfy:JSON:Input01')]
        instances = {'1:Demo': demo, '2:SystemOneAgent': agent, '3:Ntfy': ntfy}
        seen = []

        def fake_infer(q, backend, model, server, messages):
            seen.append((backend, model, messages))
            q.put({'text': json.dumps({
                'decision': {'assessment': 'very hot', 'rationale': 'fire', 'notify': True},
                'actions': {'pompiers': {'enabled': True, 'type': 'urgent',
                                         'title': 'Feu', 'message': 'Départ de feu probable'}},
            })})

        widgets = {agent._tag_backend: agent_mod.BACKEND_LOCAL, agent._tag_model: 'laya',
                   agent._tag_cooldown: 1, agent._tag_policy: 'laya'}

        def step(now):
            results = Results()
            results._node_instances = instances
            results._node_link_list = [list(l) for l in links_agent + links_ntfy]
            with patch.object(node_demo.time, 'time', return_value=now):
                results['1:Demo'] = demo.update(1, [], {}, results, {})['json']
            results['2:SystemOneAgent'] = agent.update(2, links_agent, {}, results, {})['json']
            return ntfy.update(3, links_ntfy, {}, results, {})['json']

        with patch.object(agent_mod, '_load_worker', lambda q, *a: q.put({'loaded': True})), \
                patch.object(agent_mod, '_infer_worker', fake_infer), \
                patch.object(agent_mod, 'dpg_get_value', side_effect=lambda t: widgets.get(t, '')), \
                patch.object(node_ntfy, '_post_worker') as post_worker:
            assert step(0.0) == {'enabled': False}  # not loaded: agent silent
            agent._cb_load_policy()
            agent._thread.join(timeout=2)
            step(1.0)                                # load acknowledged, inference started
            agent._thread.join(timeout=2)
            out = step(1.1)                          # response consumed, dispatched

            _wait_for(lambda: post_worker.call_count == 1)

        backend, model, messages = seen[0]
        assert (backend, model) == (agent_mod.BACKEND_LOCAL, 'laya')
        user = json.loads(messages[1]['content'])
        assert user['sensor_data']['input_0']['temp1_celsius'] == 70.0
        assert [a['key'] for a in user['available_actions']] == ['pompiers']
        assert out['sent'] is True and out['type'] == 'urgent'
        url, headers, body, _ = post_worker.call_args[0]
        assert headers['Priority'] == 'urgent'
        assert 'Départ de feu probable' in body.decode('utf-8')
