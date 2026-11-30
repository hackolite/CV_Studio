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

    def test_generic_variable_first_sample_learns_without_notifying(self):
        policy = agent_mod.LayaPolicy()
        decision, alerts = policy.decide({'input_0': {'foo': 12}}, 0.10, 10, now=0)
        assert alerts == []
        assert decision['notify'] is False
        assert decision['observations'][0]['level'] is None

    def test_generic_variable_small_change_nothing_big_change_notifies(self):
        policy = agent_mod.LayaPolicy()
        policy.decide({'input_0': {'foo': 12}}, 0.10, 10, now=0)

        _, alerts = policy.decide({'input_0': {'foo': 12.5}}, 0.10, 10, now=1)
        assert alerts == []

        _, alerts = policy.decide({'input_0': {'foo': 17}}, 0.10, 10, now=2)
        assert len(alerts) == 1
        assert alerts[0]['type'] == 'default'
        assert alerts[0]['roles'] == [agent_mod.ANY_ROLE]
        assert 'rose to 17.0' in alerts[0]['message']

    def test_temperature_rule_absolute_thresholds(self):
        policy = agent_mod.LayaPolicy()
        for value, expected in ((12, None), (13, None), (17, None),
                                (36, 'default'), (46, 'high'), (65, 'urgent'),
                                (-6, 'high')):
            policy.reset()
            _, alerts = policy.decide(
                {'input_0': {'temp1_celsius': value}}, 0.10, 0, now=0)
            got = alerts[0]['type'] if alerts else None
            assert got == expected, (value, got)
        assert alerts[0]['roles'] == ['mairie', 'samu']
        assert alerts[0]['domain'] == 'temperature'
        assert 'grand froid' in alerts[0]['message']

    @pytest.mark.parametrize('variable, value, expected_type, expected_roles', [
        ('noise_db', 125, 'urgent', ['pompiers', 'police']),
        ('noise_db', 90, 'default', ['police', 'mairie']),
        ('pm10', 85, 'high', ['prefecture', 'mairie']),
        ('pm2_5', 20, 'low', ['mairie']),
        ('co_ppm', 250, 'urgent', ['pompiers', 'samu']),
        ('co2', 2500, 'high', ['gestionnaire']),
        ('aqi', 320, 'urgent', ['samu', 'prefecture']),
        ('lux', 0.5, 'default', ['mairie']),
        ('gas_ppm', 1200, 'urgent', ['pompiers']),
    ])
    def test_domain_rules(self, variable, value, expected_type, expected_roles):
        policy = agent_mod.LayaPolicy()
        _, alerts = policy.decide({'input_0': {variable: value}}, 0.10, 0, now=0)
        assert alerts[0]['type'] == expected_type
        assert alerts[0]['roles'] == expected_roles

    def test_luminosity_sudden_spike_goes_to_police(self):
        policy = agent_mod.LayaPolicy()
        policy.decide({'input_0': {'lux': 50}}, 0.10, 0, now=0)
        _, alerts = policy.decide({'input_0': {'lux': 400}}, 0.10, 0, now=1)
        assert alerts[0]['type'] == 'high'
        assert alerts[0]['roles'] == ['police']

    def test_cooldown_suppresses_unless_more_severe(self):
        policy = agent_mod.LayaPolicy()
        _, first = policy.decide({'input_0': {'noise_db': 72}}, 0.10, 10, now=0)
        assert first[0]['type'] == 'low'

        decision, repeat = policy.decide({'input_0': {'noise_db': 73}}, 0.10, 10, now=2)
        assert repeat == []
        assert 'cooldown' in decision['suppressed']

        _, escalated = policy.decide({'input_0': {'noise_db': 130}}, 0.10, 10, now=3)
        assert escalated[0]['type'] == 'urgent'

    def test_metadata_and_bool_keys_are_ignored(self):
        items = agent_mod.numeric_items(
            {'temp': 12, 'timestamp': 1e9, 'base': 12, 'value': 12,
             'BOOL': True, 'name': 'x'})
        assert items == {'temp': 12.0}

    def test_alerts_sorted_most_severe_first(self):
        policy = agent_mod.LayaPolicy()
        _, alerts = policy.decide(
            {'input_0': {'pm10': 55}, 'input_1': {'co_ppm': 250}}, 0.10, 0, now=0)
        assert [a['variable'] for a in alerts] == ['co_ppm', 'pm10']


class TestDispatchAlerts:
    def _alerts(self):
        policy = agent_mod.LayaPolicy()
        _, alerts = policy.decide(
            {'input_0': {'temp1_celsius': 65}, 'input_1': {'noise_db': 90}},
            0.10, 0, now=0)
        return alerts

    def test_role_aware_dispatch(self):
        tools = [
            {'tool_name': 'Ntfy', 'role': 'pompiers'},
            {'tool_name': 'Ntfy', 'role': 'police'},
            {'tool_name': 'Ntfy', 'role': 'samu'},
            {'tool_name': 'Ntfy'},
            {'tool_name': 'Text2Speech'},
        ]
        actions = agent_mod.dispatch_alerts(self._alerts(), tools)
        assert actions['pompiers']['variable'] == 'temp1_celsius'
        assert actions['pompiers']['type'] == 'urgent'
        assert actions['police']['variable'] == 'noise_db'
        assert 'samu' not in actions
        assert actions['Ntfy']['variable'] == 'temp1_celsius'
        assert actions['Text2Speech']['text'].startswith('départ de feu probable')

    def test_generic_alert_reaches_every_role(self):
        policy = agent_mod.LayaPolicy()
        policy.decide({'input_0': {'foo': 10}}, 0.10, 0, now=0)
        _, alerts = policy.decide({'input_0': {'foo': 30}}, 0.10, 0, now=1)
        actions = agent_mod.dispatch_alerts(
            alerts, [{'tool_name': 'Ntfy', 'role': 'police'}, {'tool_name': 'Buzzer'}])
        assert set(actions) == {'police', 'Buzzer'}

    def test_without_discovered_tools_keys_by_role(self):
        actions = agent_mod.dispatch_alerts(self._alerts(), [])
        assert set(actions) == {'pompiers', 'police', 'mairie', 'Ntfy'}

    def test_no_alert_no_action(self):
        assert agent_mod.dispatch_alerts([], [{'tool_name': 'Ntfy'}]) == {}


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
        silent = node.build_output({'input_0': {'temp': 12}}, 10, 10, now=0)
        assert silent['agent'] == {'type': 'SystemOneAgent', 'policy': 'laya'}
        assert silent['actions'] == {}
        assert silent['BOOL'] is False

        tools = [{'tool_name': 'Ntfy', 'role': 'pompiers'}]
        loud = node.build_output({'input_0': {'temp': 70}}, 10, 10, tools, now=1)
        assert set(loud['actions']) == {'pompiers'}
        assert loud['actions']['pompiers']['enabled'] is True
        assert loud['actions']['pompiers']['type'] in node_ntfy.NTFY_TYPES
        assert loud['BOOL'] is True

    def test_discover_tools_from_result_dict(self):
        node = agent_mod.Node()
        node.tag_node_name = '2:SystemOneAgent'

        class Results(dict):
            pass

        ntfy = node_ntfy.Node()
        ntfy._get_widget = lambda tag, fallback: 'pompiers' if tag == ntfy._tag_role else fallback
        ntfy._tag_role = '3:Ntfy:RoleValue'
        results = Results()
        results._node_instances = {'3:Ntfy': ntfy, '4:Other': object()}
        results._node_link_list = [
            ['2:SystemOneAgent:JSON:Output01', '3:Ntfy:JSON:Input01'],
            ['2:SystemOneAgent:JSON:Output01', '4:Other:JSON:Input01'],
        ]
        tools = node.discover_tools(results)
        assert tools == [ntfy.get_tool_template()]
        assert tools[0]['role'] == 'pompiers'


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
            assert step(0.0) == {'enabled': False}       # 12 °C: nominal
            base['value'] = 17
            assert step(1.0) == {'enabled': False}       # 17 °C: still nominal
            base['value'] = 70
            out = step(2.0)
            assert out['sent'] is True
            assert out['type'] == 'urgent'
            assert out['roles'] == ['pompiers']
            assert thread.call_count == 1
            _, kwargs = thread.call_args
            url, headers, body = kwargs['args'][:3]
            assert url == node_ntfy.DEFAULT_URL
            assert headers['Priority'] == 'urgent'
            assert 'temp1_celsius = 70.0' in body.decode('utf-8')
