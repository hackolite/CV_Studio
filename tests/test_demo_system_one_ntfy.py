#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Tests for the Demo input node, the SystemOneAgent (laya policy) and the
Ntfy action node, including the Demo -> SystemOneAgent -> Ntfy chain."""
import json
import os
import random
import importlib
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
    for name in ('policy', 'checkpoint', 'method', 'threshold', 'min_role', 'second_role',
                 'cooldown', 'summary', 'status', 'load_btn', 'json_input'):
        setattr(agent, f'_tag_{name}', f'2:SystemOneAgent:{name}')
    return agent


def _wait_for(predicate, timeout=2.0):
    import time as _time
    deadline = _time.time() + timeout
    while not predicate() and _time.time() < deadline:
        _time.sleep(0.01)
    assert predicate()


class FakeLaya:
    """Stands in for a loaded laya agent: same ``predict(state, questions)`` contract.

    ``act`` is P(true) of the global noul; ``role_probs`` the choice
    distribution over the wired roles (missing roles share what is left).
    """

    def __init__(self, act=0.9, role_probs=None):
        self.act = act
        self.role_probs = role_probs or {}
        self.calls = []

    def predict(self, state, questions):
        self.calls.append((state, questions))
        answers = {}
        for qid, q in questions.items():
            if q['type'] == 'noul':
                if qid == agent_mod.QID_ACT:
                    p = self.act
                else:  # method B: per-role noul
                    p = self.role_probs.get(qid[len(agent_mod.QID_ROLE_PREFIX):], 0.1)
                answers[qid] = {'type': 'noul', 'noul': p, 'confidence': max(p, 1 - p),
                                'answer_confidence': max(p, 1 - p), 'action': {}}
            elif q['type'] == 'choice':
                labels = list(q['criteria'])
                known = {k: self.role_probs.get(k) for k in labels if k in self.role_probs}
                rest = [k for k in labels if k not in known]
                left = max(0.0, 1.0 - sum(known.values()))
                probs = dict(known, **{k: left / len(rest) for k in rest}) if rest else known
                best = max(probs, key=probs.get)
                answers[qid] = {'type': 'choice', 'choice': best, 'probabilities': probs,
                                'confidence': probs[best], 'answer_confidence': probs[best],
                                'action': {}}
            else:
                raise AssertionError(f'unexpected question type {q["type"]!r}')
        return {'model': 'laya-rl-agent', 'answers': answers, 'usage': {'truncated': False}}


def _load_fake(agent, fake):
    with patch.object(agent_mod, 'load_model', lambda checkpoint, **kw: fake):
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
    def test_one_global_noul_and_a_choice_over_wired_roles(self):
        tools = [{'tool_name': 'Ntfy', 'role': 'Pompiers '}, {'tool_name': 'Ntfy', 'role': 'mairie'},
                 {'tool_name': 'Ntfy', 'role': 'mairie'}, {'tool_name': 'Text2Speech'}, 'junk']
        questions, roles = agent_mod.build_questions(tools)
        assert roles == ['pompiers', 'mairie', 'Text2Speech']
        assert list(questions) == ['act', 'role']
        assert questions['act']['type'] == 'noul'
        assert set(questions['act']['criteria']) == {'true', 'false'}
        assert questions['role']['type'] == 'choice'
        assert list(questions['role']['criteria']) == ['pompiers', 'mairie', 'Text2Speech']
        assert 'pompiers' in questions['role']['criteria']['pompiers']
        text = json.dumps(questions).lower()
        for forbidden in ('temperature', 'decibel', 'pollution', 'lux', 'air quality',
                          'priority', 'severity', 'urgent'):
            assert forbidden not in text, forbidden

    def test_single_role_asks_no_choice(self):
        questions, roles = agent_mod.build_questions([{'tool_name': 'Ntfy', 'role': 'mairie'}])
        assert roles == ['mairie'] and list(questions) == ['act']

    def test_no_wired_action_gives_no_role(self):
        questions, roles = agent_mod.build_questions([])
        assert roles == [] and list(questions) == ['act']

    def test_empty_role_falls_back_to_tool_name(self):
        questions, roles = agent_mod.build_questions(
            [{'tool_name': 'Ntfy', 'role': ''}, {'tool_name': 'Ntfy', 'role': 'police'}])
        assert roles == ['Ntfy', 'police']
        assert set(questions['role']['criteria']) == {'Ntfy', 'police'}


class TestDecide:
    def _run(self, act, probs, threshold=0.5, min_role=0.0, second=1.0):
        fake = FakeLaya(act=act, role_probs=probs)
        questions, roles = agent_mod.build_questions(
            [{'tool_name': 'Ntfy', 'role': r} for r in probs])
        result = fake.predict({'summary': 'x'}, questions)
        return agent_mod.decide(result, roles, {'temp1_celsius': 70.0}, threshold, 'laya',
                                min_role, second)

    def test_noul_above_threshold_notifies_most_probable_role_only(self):
        out = self._run(0.85, {'pompiers': 0.7, 'police': 0.2, 'mairie': 0.1})
        assert list(out['actions']) == ['pompiers']
        assert out['BOOL'] is True
        assert out['decision']['act'] == 0.85
        assert out['decision']['roles'] == {'pompiers': 0.7, 'police': 0.2, 'mairie': 0.1}
        assert out['decision']['notified'] == ['pompiers']
        assert 'type' not in out['actions']['pompiers']   # priority owned by the Ntfy node
        assert out['actions']['pompiers']['message'] == \
            'temp1_celsius=70 | act P=0.85 | role P=0.70'
        assert out['agent'] == {'type': 'SystemOneAgent', 'policy': 'laya', 'checkpoint': 'laya'}
        assert agent_mod.format_decision(out) == \
            'act 0.85 | pompiers 0.70, police 0.20, mairie 0.10 -> pompiers'

    def test_noul_below_threshold_sends_nothing(self):
        out = self._run(0.49, {'pompiers': 0.9, 'mairie': 0.1})
        assert out['actions'] == {} and out['BOOL'] is False
        assert out['decision']['roles'] == {'pompiers': 0.9, 'mairie': 0.1}  # still reported
        assert agent_mod.format_decision(out).endswith('-> nothing')

    def test_single_role_is_the_recipient(self):
        out = self._run(0.6, {'mairie': 1.0})
        assert list(out['actions']) == ['mairie']
        assert out['actions']['mairie']['message'] == 'temp1_celsius=70 | act P=0.60'

    def test_min_role_confidence_blocks_weak_argmax(self):
        probs = {'pompiers': 0.4, 'police': 0.35, 'mairie': 0.25}
        assert self._run(0.9, probs, min_role=0.5)['BOOL'] is False
        assert list(self._run(0.9, probs, min_role=0.4)['actions']) == ['pompiers']

    def test_second_role_threshold(self):
        probs = {'pompiers': 0.5, 'police': 0.4, 'mairie': 0.1}
        assert list(self._run(0.9, probs, second=0.4)['actions']) == ['pompiers', 'police']
        assert list(self._run(0.9, probs, second=0.45)['actions']) == ['pompiers']
        assert list(self._run(0.9, probs, second=1.0)['actions']) == ['pompiers']

    def test_malformed_result_raises(self):
        with pytest.raises(ValueError):
            agent_mod.decide({'answers': {}}, ['pompiers'], {}, 0.5, 'laya')
        with pytest.raises(ValueError):
            agent_mod.decide({'answers': {'act': {'type': 'noul', 'noul': 0.9},
                                          'role': {'type': 'choice', 'choice': 'a'}}},
                             ['a', 'b'], {}, 0.5, 'laya')
        with pytest.raises(ValueError):
            agent_mod.decide('not a dict', [], {}, 0.5, 'laya')


class TestMethods:
    TOOLS = [{'tool_name': 'Ntfy', 'role': 'pompiers'}, {'tool_name': 'Ntfy', 'role': 'police'},
             {'tool_name': 'Ntfy', 'role': 'mairie'}]

    def _run(self, method, fake, tools=None, threshold=0.5, min_role=0.0, second=1.0):
        questions, roles = agent_mod.build_questions(tools or self.TOOLS, method)
        result = fake.predict({'summary': 'x'}, questions)
        return questions, agent_mod.decide(result, roles, {'t': 1.0}, threshold, 'laya',
                                           min_role, second, method)

    def test_method_list_and_default(self):
        assert agent_mod.METHODS == ['A: noul + choice', 'B: noul per role', 'C: choice only']
        assert agent_mod.DEFAULT_METHOD == agent_mod.METHOD_A

    def test_b_one_noul_per_role_several_recipients(self):
        fake = FakeLaya(role_probs={'pompiers': 0.8, 'police': 0.6, 'mairie': 0.2})
        questions, out = self._run(agent_mod.METHOD_B, fake)
        assert list(questions) == ['notify_pompiers', 'notify_police', 'notify_mairie']
        assert all(q['type'] == 'noul' for q in questions.values())
        assert list(out['actions']) == ['pompiers', 'police']
        assert out['decision']['act'] == 0.8
        assert out['decision']['roles'] == {'pompiers': 0.8, 'police': 0.6, 'mairie': 0.2}
        assert agent_mod.format_decision(out) == \
            'act 0.80 | pompiers 0.80, police 0.60, mairie 0.20 -> pompiers, police'

    def test_b_nothing_above_threshold(self):
        fake = FakeLaya(role_probs={'pompiers': 0.4, 'police': 0.3, 'mairie': 0.2})
        _, out = self._run(agent_mod.METHOD_B, fake)
        assert out['actions'] == {} and out['BOOL'] is False

    def test_b_single_role(self):
        _, out = self._run(agent_mod.METHOD_B, FakeLaya(role_probs={'mairie': 0.7}),
                           tools=[{'tool_name': 'Ntfy', 'role': 'mairie'}])
        assert list(out['actions']) == ['mairie']

    def test_c_choice_with_nothing_option(self):
        fake = FakeLaya(role_probs={'pompiers': 0.6, 'police': 0.1, 'mairie': 0.1,
                                    'nothing': 0.2})
        questions, out = self._run(agent_mod.METHOD_C, fake)
        assert list(questions) == ['role']
        assert list(questions['role']['criteria']) == ['pompiers', 'police', 'mairie', 'nothing']
        assert list(out['actions']) == ['pompiers']
        assert abs(out['decision']['act'] - 0.8) < 1e-6
        assert out['decision']['nothing'] == 0.2
        assert 'nothing' not in out['decision']['roles']
        assert agent_mod.format_decision(out).endswith('mairie 0.10, nothing 0.20 -> pompiers')

    def test_c_nothing_wins_sends_nothing(self):
        fake = FakeLaya(role_probs={'pompiers': 0.3, 'police': 0.1, 'mairie': 0.0,
                                    'nothing': 0.6})
        _, out = self._run(agent_mod.METHOD_C, fake)
        assert out['actions'] == {} and out['BOOL'] is False

    def test_c_single_role_still_asks_choice(self):
        questions, roles = agent_mod.build_questions(
            [{'tool_name': 'Ntfy', 'role': 'mairie'}], agent_mod.METHOD_C)
        assert list(questions['role']['criteria']) == ['mairie', 'nothing']

    def test_c_second_role_threshold(self):
        fake = FakeLaya(role_probs={'pompiers': 0.45, 'police': 0.4, 'mairie': 0.05,
                                    'nothing': 0.1})
        _, out = self._run(agent_mod.METHOD_C, fake, second=0.4)
        assert list(out['actions']) == ['pompiers', 'police']

    def test_unknown_method_falls_back_to_a(self):
        questions, _ = agent_mod.build_questions(self.TOOLS, 'bogus')
        assert list(questions) == ['act', 'role']

    def test_node_switches_method_and_persists_it(self):
        agent = _agent()
        values = {agent._tag_method: agent_mod.METHOD_B}
        agent._widget = lambda tag, fallback: values.get(tag, fallback)
        fake = FakeLaya(role_probs={'pompiers': 0.9, 'mairie': 0.7})
        _load_fake(agent, fake)
        agent._read_cooldown = lambda: 0
        inference = TestInference()
        out = inference._cycle(agent, inference._results(agent, ['pompiers', 'mairie'], {'t': 1}))
        assert list(fake.calls[0][1]) == ['notify_pompiers', 'notify_mairie']
        assert list(out['actions']) == ['pompiers', 'mairie']
        assert out['decision']['method'] == agent_mod.METHOD_B
        assert agent.get_setting_dict(2)['method'] == agent_mod.METHOD_B
        # Switching the method re-asks even though the readings did not change.
        values[agent._tag_method] = agent_mod.METHOD_C
        agent._cb_method_changed(None, agent_mod.METHOD_C)
        inference._cycle(agent, inference._results(agent, ['pompiers', 'mairie'], {'t': 1}))
        assert list(fake.calls[1][1]) == ['role']
        fresh = _agent()
        fresh.set_setting_dict(2, {'method': agent_mod.METHOD_C})
        assert fresh._method == agent_mod.METHOD_C


class TestLoad:
    def test_missing_package_shows_install_hint(self):
        agent = _agent()
        statuses = []
        agent._set_status = statuses.append
        with patch.dict(sys.modules, {'laya': None}), \
                patch.object(agent_mod, '_pip_install_laya') as pip:
            agent._cb_load_policy()
            agent._thread.join(timeout=2)
        agent.update(2, [], {}, {}, {})
        assert pip.called   # Load tries to install laya into the running interpreter
        assert agent._loaded is False
        assert any('pip install laya' in s for s in statuses)
        assert agent._load_label() == 'Load laya'

    def test_auto_install_then_import_retry(self):
        calls = []

        def fake_pip(progress=None):
            calls.append('pip')
            sys.modules['laya'] = MagicMock()

        with patch.dict(sys.modules, {'laya': None}), \
                patch.object(agent_mod, '_pip_install_laya', fake_pip):
            mod = agent_mod._import_laya(auto_install=True)
        assert calls == ['pip'] and mod is not None

    def test_pip_failure_is_reported_not_raised_as_crash(self):
        proc = MagicMock(returncode=1, stderr='ERROR: No matching distribution', stdout='')
        with patch.object(agent_mod.subprocess, 'run', return_value=proc):
            with pytest.raises(RuntimeError, match='pip install laya failed: ERROR'):
                agent_mod._pip_install_laya()

    def test_broken_torchvision_is_masked_before_laya_import(self):
        import types
        bad = types.ModuleType('torchvision')
        laya_fake = MagicMock()
        real_import = importlib.import_module

        def import_module(name, *a, **kw):
            if name == 'torchvision':
                raise RuntimeError('operator torchvision::nms does not exist')
            if name == 'laya':
                return laya_fake
            return real_import(name, *a, **kw)

        messages = []
        with patch.dict(sys.modules, {'torchvision': bad, 'torchvision.ops': bad}), \
                patch.object(agent_mod.importlib, 'import_module', import_module):
            mod = agent_mod._import_laya(progress=messages.append)
            assert sys.modules['torchvision'] is None
            assert 'torchvision.ops' not in sys.modules
        assert mod is laya_fake
        assert messages and 'torchvision::nms' in messages[0]

    def test_working_torchvision_left_untouched(self):
        good = MagicMock()
        with patch.dict(sys.modules, {'torchvision': good}):
            assert agent_mod._guard_torchvision() is True
            assert sys.modules['torchvision'] is good

    def test_frozen_exe_gets_rebuild_hint_and_no_pip(self):
        with patch.object(agent_mod.sys, 'frozen', True, create=True), \
                patch.dict(sys.modules, {'laya': None}), \
                patch.object(agent_mod, '_pip_install_laya') as pip:
            with pytest.raises(RuntimeError, match='not bundled in this CV_Studio executable'):
                agent_mod._import_laya(auto_install=True)
        assert not pip.called

    def test_install_hint_names_interpreter_and_missing_dependency(self):
        hint = agent_mod.install_hint(ModuleNotFoundError(name='laya'))
        assert hint.startswith('laya not installed') and sys.executable in hint
        dep = agent_mod.install_hint(ModuleNotFoundError(name='vegaml'))
        assert 'dependency missing: vegaml' in dep and 'not installed' not in dep
        with patch.dict(sys.modules, {'laya': None}):
            with pytest.raises(RuntimeError, match='pip install laya'):
                agent_mod._import_laya()

    def test_no_actions_label_widget(self):
        source = open(agent_mod.__file__, encoding='utf-8').read()
        assert 'ToolsValue' not in source and "'Actions: '" not in source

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
        fake = FakeLaya(act=0.7)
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
        assert list(questions) == ['act']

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
        fake.predict = MagicMock(return_value={'answers': {'act': {'type': 'choice'}}})
        statuses = []
        agent._set_status = statuses.append
        _load_fake(agent, fake)
        assert self._cycle(agent, self._results(agent, ['police'], {'t': 1})) == {}
        assert any('malformed answer' in s for s in statuses)

    def test_without_wired_action_no_predict(self):
        agent = _agent()
        fake = FakeLaya()
        statuses = []
        agent._set_status = statuses.append
        _load_fake(agent, fake)
        assert self._cycle(agent, self._results(agent, [], {'t': 1})) == {}
        assert fake.calls == []
        assert 'no action node connected' in statuses[-1]

    def test_new_sliders_read_from_widgets_and_persisted(self):
        agent = _agent()
        agent._widget = lambda tag, fallback: {
            agent._tag_threshold: 0.3, agent._tag_min_role: 0.45,
            agent._tag_second_role: 0.4}.get(tag, fallback)
        fake = FakeLaya(act=0.35, role_probs={'pompiers': 0.5, 'police': 0.4})
        _load_fake(agent, fake)
        out = self._cycle(agent, self._results(agent, ['pompiers', 'police'], {'t': 1}))
        assert out['decision']['threshold'] == 0.3
        assert out['decision']['min_role_confidence'] == 0.45
        assert out['decision']['second_role_threshold'] == 0.4
        assert list(out['actions']) == ['pompiers', 'police']
        settings = agent.get_setting_dict(2)
        assert agent._tag_min_role in settings and agent._tag_second_role in settings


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

class TestNtfyBlink:
    def _node(self):
        n = node_ntfy.Node()
        n.tag_node_name = '3:Ntfy'
        n.TYPE_JSON = 'JSON'   # robust to cross-file mocking of DpgNodeABC
        n._white_theme = 'WHITE'
        n._original_theme = 'ORIG'
        n.send = lambda action: True
        return n

    def test_blinks_while_action_active_then_restores(self):
        n = self._node()
        bound = []
        n._bind_theme = bound.append
        n._handle_blink(True, now=100.0)
        n._handle_blink(True, now=100.2)
        n._handle_blink(True, now=100.7)
        assert bound == ['WHITE', 'WHITE', 'ORIG']
        n._handle_blink(False, now=101.0)        # held: still blinking
        assert n._blink_active is True
        n._handle_blink(False, now=100.7 + node_ntfy.Node.MIN_BLINK_DURATION)
        assert n._blink_active is False and bound[-1] == 'ORIG'

    def test_bool_trigger_single_tick_still_blinks(self):
        n = self._node()
        bound = []
        n._bind_theme = bound.append
        with patch.object(node_ntfy.time, 'time', side_effect=[10.0, 10.1, 10.6]):
            n.update(3, [('1:T:JSON:Output01', '3:Ntfy:JSON:Input01')], {},
                     {'1:T': {'BOOL': True}}, {})
            n.update(3, [('1:T:JSON:Output01', '3:Ntfy:JSON:Input01')], {},
                     {'1:T': {'BOOL': True}}, {})   # not rising anymore: action empty
            n.update(3, [('1:T:JSON:Output01', '3:Ntfy:JSON:Input01')], {},
                     {'1:T': {'BOOL': True}}, {})
        assert bound == ['WHITE', 'WHITE', 'ORIG']
        assert n._blink_active is True

    def test_not_notified_does_not_blink(self):
        n = self._node()
        bound = []
        n._bind_theme = bound.append
        n.update(3, [('2:A:JSON:Output01', '3:Ntfy:JSON:Input01')], {},
                 {'2:A': {'actions': {}, 'BOOL': False}}, {})
        assert bound == [] and n._blink_active is False


class TestChain:
    def test_demo_to_agent_to_two_ntfy(self):
        demo = node_demo.Node()
        demo.tag_node_name = '1:Demo'
        demo._read_controls = lambda: (1.0, 0.0, 'temp1_celsius', 70)

        agent = _agent()
        agent._read_cooldown = lambda: 1

        def ntfy(key, role, ntfy_type):
            n = node_ntfy.Node()
            n.tag_node_name = key
            n._tag_role = key + ':RoleValue'
            n._tag_type = key + ':TypeValue'
            n._get_widget = lambda tag, fallback, _n=n: (
                role if tag == _n._tag_role else ntfy_type if tag == _n._tag_type else fallback)
            return n

        mairie = ntfy('3:Ntfy', 'mairie', 'low')
        pompiers = ntfy('4:Ntfy', 'pompiers', 'urgent')

        class Results(dict):
            pass

        links_agent = [('1:Demo:JSON:Output01', '2:SystemOneAgent:JSON:Input00')]
        links_mairie = [('2:SystemOneAgent:JSON:Output01', '3:Ntfy:JSON:Input01')]
        links_pompiers = [('2:SystemOneAgent:JSON:Output01', '4:Ntfy:JSON:Input01')]
        instances = {'1:Demo': demo, '2:SystemOneAgent': agent,
                     '3:Ntfy': mairie, '4:Ntfy': pompiers}
        fake = FakeLaya(act=0.92, role_probs={'pompiers': 0.8, 'mairie': 0.2})

        def step(now):
            results = Results()
            results._node_instances = instances
            results._node_link_list = [list(l) for l in
                                       links_agent + links_mairie + links_pompiers]
            with patch.object(node_demo.time, 'time', return_value=now):
                results['1:Demo'] = demo.update(1, [], {}, results, {})['json']
            results['2:SystemOneAgent'] = agent.update(2, links_agent, {}, results, {})['json']
            return (mairie.update(3, links_mairie, {}, results, {})['json'],
                    pompiers.update(4, links_pompiers, {}, results, {})['json'])

        with patch.object(node_ntfy, '_post_worker') as post_worker:
            assert step(0.0) == ({'enabled': False}, {'enabled': False})  # not loaded
            _load_fake(agent, fake)
            step(1.0)                                 # load acknowledged, predict started
            agent._thread.join(timeout=2)
            out_mairie, out_pompiers = step(1.1)      # answers consumed, dispatched
            _wait_for(lambda: post_worker.call_count == 1)

        state, questions = fake.calls[0]
        assert state['readings']['temp1_celsius']['value'] == 70.0
        assert list(questions) == ['act', 'role']
        assert set(questions['role']['criteria']) == {'mairie', 'pompiers'}
        assert out_mairie == {'enabled': False}
        assert out_pompiers['sent'] is True
        url, headers, body, _ = post_worker.call_args[0]
        assert headers['Priority'] == 'urgent'        # configured on the Ntfy node
        text = body.decode('utf-8')
        assert 'temp1_celsius=70' in text and 'act P=0.92' in text and 'role P=0.80' in text

    def test_chain_below_threshold_posts_nothing(self):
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

        def step():
            results = Results()
            results._node_instances = {'2:SystemOneAgent': agent, '3:Ntfy': ntfy}
            results._node_link_list = [list(l) for l in links_agent + links_ntfy]
            results['1:Demo'] = {'temp1_celsius': 12, 'variable': 'temp1_celsius'}
            results['2:SystemOneAgent'] = agent.update(2, links_agent, {}, results, {})['json']
            return ntfy.update(3, links_ntfy, {}, results, {})['json']

        with patch.object(node_ntfy, '_post_worker') as post_worker:
            _load_fake(agent, FakeLaya(act=0.2))
            step()
            agent._thread.join(timeout=2)
            out = step()
            assert out == {'enabled': False}
            assert agent._last_output['BOOL'] is False
            assert post_worker.call_count == 0
