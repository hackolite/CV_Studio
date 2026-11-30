#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Tests for the Demo input node, the SystemOneAgent (laya policy) and the
Ntfy action node, including the Demo -> SystemOneAgent -> Ntfy chain."""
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
# Laya policy
# ----------------------------------------------------------------------

class TestLayaPolicy:
    def test_classify_levels(self):
        classify = agent_mod.LayaPolicy.classify
        assert classify(0.05, 0.10) is None
        assert classify(0.15, 0.10) == 'low'
        assert classify(0.40, 0.10) == 'default'
        assert classify(0.80, 0.10) == 'high'
        assert classify(1.50, 0.10) == 'urgent'

    def test_first_sample_learns_without_notifying(self):
        policy = agent_mod.LayaPolicy()
        decision, action = policy.decide(
            {'input_0': {'temp1_celsius': 12}}, 0.10, 10, now=0)
        assert action is None
        assert decision['notify'] is False
        assert decision['observations'][0]['status'] == 'learning'

    def test_small_change_sends_nothing_big_change_notifies(self):
        policy = agent_mod.LayaPolicy()
        policy.decide({'input_0': {'temp1_celsius': 12}}, 0.10, 10, now=0)

        _, action = policy.decide({'input_0': {'temp1_celsius': 12.5}}, 0.10, 10, now=1)
        assert action is None

        _, action = policy.decide({'input_0': {'temp1_celsius': 17}}, 0.10, 10, now=2)
        assert action is not None
        assert action['type'] == 'default'
        assert action['title'] == 'temp1_celsius'
        assert 'rose to 17.0' in action['message']

    def test_cooldown_suppresses_unless_more_severe(self):
        policy = agent_mod.LayaPolicy()
        policy.decide({'input_0': {'t': 12}}, 0.10, 10, now=0)
        _, first = policy.decide({'input_0': {'t': 14}}, 0.10, 10, now=1)
        assert first['type'] == 'low'

        decision, repeat = policy.decide({'input_0': {'t': 14.2}}, 0.10, 10, now=2)
        assert repeat is None
        assert 'cooldown' in decision['suppressed']

        _, escalated = policy.decide({'input_0': {'t': 40}}, 0.10, 10, now=3)
        assert escalated is not None
        assert escalated['type'] == 'urgent'

        _, after = policy.decide({'input_0': {'t': 40}}, 0.10, 10, now=20)
        assert after is not None or policy.baselines['t'] > 12

    def test_metadata_and_bool_keys_are_ignored(self):
        items = agent_mod.numeric_items(
            {'temp': 12, 'timestamp': 1e9, 'base': 12, 'value': 12,
             'BOOL': True, 'name': 'x'})
        assert items == {'temp': 12.0}

    def test_highest_severity_variable_wins(self):
        policy = agent_mod.LayaPolicy()
        policy.decide({'input_0': {'a': 10}, 'input_1': {'b': 10}}, 0.10, 0, now=0)
        _, action = policy.decide({'input_0': {'a': 12}, 'input_1': {'b': 30}},
                                  0.10, 0, now=1)
        assert action['title'] == 'b'
        assert action['type'] == 'urgent'


class TestSystemOneAgentLoadButton:
    def _agent(self):
        agent = agent_mod.Node()
        agent.tag_node_name = '2:SystemOneAgent'
        agent._tag_sensitivity = '2:SystemOneAgent:SensitivityValue'
        agent._tag_cooldown = '2:SystemOneAgent:CooldownValue'
        agent._read_int = lambda tag, fallback: 0
        agent._current_policy_name = lambda: 'laya'
        return agent

    def test_inactive_until_loaded(self):
        agent = self._agent()
        links = [('1:Demo:JSON:Output01', '2:SystemOneAgent:JSON:Input00')]
        results = {'1:Demo': {'t': 12}}
        assert agent.update(2, links, {}, results, {})['json'] == {}
        assert agent._policy.baselines == {}

        agent._cb_load_policy()
        out = agent.update(2, links, {}, results, {})['json']
        assert out['agent']['policy'] == 'laya'
        assert agent._policy.baselines == {'t': 12.0}

    def test_reload_resets_baseline_and_changing_policy_unloads(self):
        agent = self._agent()
        agent._cb_load_policy()
        agent._policy.decide({'input_0': {'t': 12}}, 0.1, 0, now=0)
        agent._cb_load_policy()
        assert agent._policy.baselines == {}
        assert agent._load_label() == 'Reload laya'

        agent._cb_policy_changed(None, 'other')
        assert agent._policy_loaded is False
        assert agent._load_label() == 'Load laya'

    def test_loaded_state_persisted(self):
        agent = self._agent()
        agent._cb_load_policy()
        assert agent.get_setting_dict(2)['policy_loaded'] is True
        fresh = self._agent()
        fresh.set_setting_dict(2, {'policy_loaded': True})
        assert fresh._policy_loaded is True


class TestSystemOneAgentBuildOutput:
    def test_super_json_shape_with_and_without_action(self):
        node = agent_mod.Node()
        silent = node.build_output({'input_0': {'t': 12}}, 10, 10, now=0)
        assert silent['agent'] == {'type': 'SystemOneAgent', 'policy': 'laya'}
        assert silent['actions'] == {}

        loud = node.build_output({'input_0': {'t': 17}}, 10, 10, now=1)
        assert set(loud['actions']) == {'Ntfy'}
        assert loud['actions']['Ntfy']['enabled'] is True
        assert loud['actions']['Ntfy']['type'] in node_ntfy.NTFY_TYPES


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

    def test_bool_trigger_fires_on_rising_edge_only(self):
        node = self._node()
        assert node._extract_action({'BOOL': True})['enabled'] is True
        assert node._extract_action({'BOOL': True}) == {}
        assert node._extract_action({'BOOL': False}) == {}
        assert node._extract_action({'BOOL': True}) != {}


# ----------------------------------------------------------------------
# Demo -> SystemOneAgent -> Ntfy chain
# ----------------------------------------------------------------------

class TestChain:
    def test_demo_to_agent_to_ntfy(self):
        demo = node_demo.Node()
        demo.tag_node_name = '1:Demo'
        base = {'value': 12}
        demo._read_controls = lambda: (1.0, 0.0, 'temp1_celsius', base['value'])

        agent = agent_mod.Node()
        agent.tag_node_name = '2:SystemOneAgent'
        agent._tag_sensitivity = '2:SystemOneAgent:SensitivityValue'
        agent._tag_cooldown = '2:SystemOneAgent:CooldownValue'
        agent._read_int = lambda tag, fallback: 0 if 'Cooldown' in tag else 10
        agent._current_policy_name = lambda: 'laya'
        agent._cb_load_policy()

        ntfy = node_ntfy.Node()
        ntfy.tag_node_name = '3:Ntfy'
        ntfy._get_widget = lambda tag, fallback: fallback

        links_agent = [('1:Demo:JSON:Output01', '2:SystemOneAgent:JSON:Input00')]
        links_ntfy = [('2:SystemOneAgent:JSON:Output01', '3:Ntfy:JSON:Input01')]

        def step(now):
            results = {}
            with patch.object(node_demo.time, 'time', return_value=now):
                results['1:Demo'] = demo.update(1, [], {}, results, {})['json']
            results['2:SystemOneAgent'] = agent.update(2, links_agent, {}, results, {})['json']
            return ntfy.update(3, links_ntfy, {}, results, {})['json']

        with patch.object(node_ntfy.threading, 'Thread') as thread:
            assert step(0.0) == {'enabled': False}       # learning baseline
            assert step(1.0) == {'enabled': False}       # 12 again: nothing
            base['value'] = 17
            out = step(2.0)
            assert out['sent'] is True
            assert out['type'] == 'default'
            assert thread.call_count == 1
            _, kwargs = thread.call_args
            url, headers, body = kwargs['args'][:3]
            assert url == node_ntfy.DEFAULT_URL
            assert headers['Priority'] == 'default'
            assert b'temp1_celsius rose to 17.0' in body
