#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""SystemOneAgent — fast, reactive (no LLM) agent driven by a selectable policy.

Unlike the LLM agents (Ambiance / Security), this agent reacts instantly to the
values of its JSON inputs, "System 1" style. The behaviour is picked through
the *Policy* combo box; the first policy is ``laya``:

    laya  — watches every numeric variable of the connected inputs, keeps a
            moving baseline per variable and reacts to deviations from it.
            Depending on the magnitude of the deviation it chooses the ntfy
            notification type (``low`` / ``default`` / ``high`` / ``urgent``)
            or decides to send nothing.

Layout::

    Policy combo (laya) + Load button  <- the policy runs only once loaded
    Sensitivity slider (%)    <- minimum deviation that triggers a notification
    Cooldown slider (s)       <- minimum delay between two notifications
    JsonInput  (collapsible)  <- aggregated input JSON
    + Add Input / - Remove Input
    Status / JSON output
    Input 1..N

Output Super JSON (consumed by the Ntfy action node)::

    {"agent": {"type": "SystemOneAgent", "policy": "laya"},
     "decision": {...},
     "actions": {"Ntfy": {"enabled": true, "type": "high",
                          "title": "temp1_celsius",
                          "message": "temp1_celsius rose to 17.0 (+41% vs 12.0)"}}}

When the policy decides to stay silent, ``actions`` is an empty dict.
"""

import json
import time

import dearpygui.dearpygui as dpg

from node_editor.util import dpg_get_value, dpg_set_value
from node.basenode import Node as BaseNode

_AGENT_TYPE = 'SystemOneAgent'

POLICY_LAYA = 'laya'
POLICIES = [POLICY_LAYA]

NOTIFICATION_TYPES = ['low', 'default', 'high', 'urgent']

DEFAULT_SENSITIVITY_PCT = 10
DEFAULT_COOLDOWN_S = 10

# Keys of the input JSON that are metadata, not measurements.
_IGNORED_KEYS = frozenset({'timestamp', 'time', 'ts', 'base', 'value'})


def numeric_items(data):
    """Return ``{name: float}`` for every measurable numeric field of ``data``."""
    items = {}
    if not isinstance(data, dict):
        return items
    for key, value in data.items():
        if key in _IGNORED_KEYS or isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            items[str(key)] = float(value)
    return items


class LayaPolicy:
    """Deviation-from-baseline heuristic.

    For each variable an exponential moving baseline is kept. The relative
    deviation ``|v - baseline| / max(|baseline|, 1)`` is compared to the
    sensitivity ``s``::

        ratio <  s        -> nothing
        ratio <  2.5 * s  -> low
        ratio <  5   * s  -> default
        ratio < 10   * s  -> high
        otherwise         -> urgent

    The baseline keeps adapting, so a value that stays at its new level is
    progressively considered normal again (habituation). A per-variable
    cooldown avoids flooding; a more severe type bypasses the cooldown.
    """

    name = POLICY_LAYA

    def __init__(self, alpha=0.1):
        self.alpha = alpha
        self.baselines = {}
        self.last_notified = {}

    def reset(self):
        self.baselines.clear()
        self.last_notified.clear()

    @staticmethod
    def classify(ratio, sensitivity):
        sensitivity = max(float(sensitivity), 0.001)
        if ratio < sensitivity:
            return None
        if ratio < 2.5 * sensitivity:
            return 'low'
        if ratio < 5 * sensitivity:
            return 'default'
        if ratio < 10 * sensitivity:
            return 'high'
        return 'urgent'

    def _update_baseline(self, name, value):
        baseline = self.baselines.get(name)
        if baseline is None:
            self.baselines[name] = value
            return None
        self.baselines[name] = baseline + self.alpha * (value - baseline)
        return baseline

    def decide(self, aggregated, sensitivity, cooldown_s, now=None):
        """Return ``(decision, action_or_None)`` for the aggregated inputs."""
        if now is None:
            now = time.time()

        observations = []
        best = None
        for input_name, data in sorted(aggregated.items()):
            for var_name, value in numeric_items(data).items():
                baseline = self._update_baseline(var_name, value)
                if baseline is None:
                    observations.append({'variable': var_name, 'value': value,
                                         'status': 'learning'})
                    continue
                delta = value - baseline
                ratio = abs(delta) / max(abs(baseline), 1.0)
                level = self.classify(ratio, sensitivity)
                observations.append({
                    'variable': var_name,
                    'value': round(value, 2),
                    'baseline': round(baseline, 2),
                    'deviation_pct': round(ratio * 100, 1),
                    'level': level,
                    'source': input_name,
                })
                if level is None:
                    continue
                rank = NOTIFICATION_TYPES.index(level)
                if best is None or rank > best['rank']:
                    best = {'rank': rank, 'level': level, 'variable': var_name,
                            'value': value, 'baseline': baseline,
                            'delta': delta, 'ratio': ratio}

        decision = {'policy': self.name, 'observations': observations,
                    'notify': False}
        if best is None:
            return decision, None

        previous = self.last_notified.get(best['variable'])
        if previous is not None:
            elapsed = now - previous['time']
            if elapsed < cooldown_s and best['rank'] <= previous['rank']:
                decision['suppressed'] = (
                    f"{best['variable']} in cooldown "
                    f"({int(cooldown_s - elapsed)} s left)")
                return decision, None

        self.last_notified[best['variable']] = {'time': now, 'rank': best['rank']}
        direction = 'rose' if best['delta'] > 0 else 'fell'
        sign = '+' if best['delta'] > 0 else '-'
        message = (f"{best['variable']} {direction} to {best['value']:.1f} "
                   f"({sign}{best['ratio'] * 100:.0f}% vs {best['baseline']:.1f})")
        action = {
            'enabled': True,
            'type': best['level'],
            'title': best['variable'],
            'message': message,
            'tags': ['warning'] if best['rank'] >= 2 else ['information_source'],
        }
        decision['notify'] = True
        decision['selected'] = best['variable']
        decision['type'] = best['level']
        return decision, action


_POLICY_CLASSES = {POLICY_LAYA: LayaPolicy}


def make_policy(name):
    cls = _POLICY_CLASSES.get(name, LayaPolicy)
    return cls()


class FactoryNode:
    node_label = _AGENT_TYPE
    node_tag = _AGENT_TYPE

    def __init__(self):
        pass

    def add_node(self, parent, node_id, pos=None, opencv_setting_dict=None,
                 callback=None):
        if pos is None:
            pos = [0, 0]
        node = Node()
        return node.add_node(parent, node_id, pos, opencv_setting_dict, callback)


class Node(BaseNode):
    _ver = '0.0.1'
    node_label = _AGENT_TYPE
    node_tag = _AGENT_TYPE

    _NUM_INPUTS_DEFAULT = 1
    _MAX_INPUTS = 16

    def __init__(self):
        self.num_inputs = self._NUM_INPUTS_DEFAULT
        self._opencv_setting_dict = {}
        self._policy = make_policy(POLICY_LAYA)
        self._policy_loaded = False
        self._tag_load_btn = None
        self._last_output = {}
        self._parent = None
        self._show_json_input = True
        self._last_json_input_text = None
        self._tag_policy = None
        self._tag_sensitivity = None
        self._tag_cooldown = None
        self._tag_json_input = None
        self._tag_status = None
        self._tag_out_val = None

    # ------------------------------------------------------------------
    # GUI construction
    # ------------------------------------------------------------------

    def add_node(self, parent, node_id, pos=None, opencv_setting_dict=None,
                 callback=None):
        if pos is None:
            pos = [0, 0]
        self._opencv_setting_dict = opencv_setting_dict or {}
        w = self._opencv_setting_dict.get('process_width', 320)

        tag = str(node_id) + ':' + self.node_tag
        self.tag_node_name = tag
        self._parent = parent

        self._tag_policy = tag + ':PolicyValue'
        self._tag_load_btn = tag + ':LoadPolicyBtn'
        self._tag_sensitivity = tag + ':SensitivityValue'
        self._tag_cooldown = tag + ':CooldownValue'
        self._tag_json_input = tag + ':JsonInputValue'
        self._tag_status = tag + ':StatusValue'

        tag_out = tag + ':' + self.TYPE_JSON + ':Output01'
        self._tag_out_val = tag + ':' + self.TYPE_JSON + ':Output01Value'

        with dpg.node(tag=tag, parent=parent, label=self.node_label, pos=pos):

            with dpg.node_attribute(
                tag=tag + ':PolicyAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_combo(
                    tag=self._tag_policy,
                    label='Policy',
                    items=POLICIES,
                    default_value=POLICY_LAYA,
                    width=w - 70,
                    callback=self._cb_policy_changed,
                )
                dpg.add_button(
                    tag=self._tag_load_btn,
                    label=self._load_label(),
                    width=w,
                    callback=self._cb_load_policy,
                )

            with dpg.node_attribute(
                tag=tag + ':SensitivityAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_slider_int(
                    tag=self._tag_sensitivity,
                    label='Sensitivity %',
                    default_value=DEFAULT_SENSITIVITY_PCT,
                    min_value=1,
                    max_value=100,
                    width=w - 110,
                )

            with dpg.node_attribute(
                tag=tag + ':CooldownAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_slider_int(
                    tag=self._tag_cooldown,
                    label='Cooldown (s)',
                    default_value=DEFAULT_COOLDOWN_S,
                    min_value=0,
                    max_value=300,
                    width=w - 110,
                )

            with dpg.node_attribute(
                tag=tag + ':JsonInputAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_button(
                    label='JsonInput',
                    width=w,
                    callback=self._cb_toggle_json_input,
                )
                dpg.add_input_text(
                    tag=self._tag_json_input,
                    default_value='',
                    multiline=True,
                    width=w,
                    height=100,
                    readonly=True,
                    show=self._show_json_input,
                )

            with dpg.node_attribute(
                tag=tag + ':InputMgmt',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_button(label='+ Add Input', width=w,
                               callback=self._cb_add_input,
                               user_data=(node_id, parent))
                dpg.add_button(label='- Remove Input', width=w,
                               callback=self._cb_remove_input,
                               user_data=(node_id, parent))

            with dpg.node_attribute(
                tag=tag + ':StatusAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_text(tag=self._tag_status, default_value='[*] READY')

            with dpg.node_attribute(
                tag=tag_out,
                attribute_type=dpg.mvNode_Attr_Output,
            ):
                dpg.add_text(tag=self._tag_out_val, default_value='JSON Output')

            for i in range(self.num_inputs):
                self._create_input_slot(tag, i)

        return self

    # ------------------------------------------------------------------
    # Input slot management
    # ------------------------------------------------------------------

    def _slot_tag(self, idx):
        return self.tag_node_name + ':' + self.TYPE_JSON + f':Input{idx:02d}'

    def _create_input_slot(self, tag, idx):
        slot_tag = tag + ':' + self.TYPE_JSON + f':Input{idx:02d}'
        if dpg.does_item_exist(slot_tag):
            return
        with dpg.node_attribute(
            tag=slot_tag,
            attribute_type=dpg.mvNode_Attr_Input,
            parent=tag,
        ):
            dpg.add_text(default_value=f'Input {idx + 1}')

    def _cb_add_input(self, sender, app_data, user_data):
        node_id, _parent = user_data
        tag = str(node_id) + ':' + self.node_tag
        if self.num_inputs < self._MAX_INPUTS:
            self._create_input_slot(tag, self.num_inputs)
            self.num_inputs += 1

    def _cb_remove_input(self, sender, app_data, user_data):
        node_id, _parent = user_data
        tag = str(node_id) + ':' + self.node_tag
        if self.num_inputs > 1:
            slot_tag = tag + ':' + self.TYPE_JSON + f':Input{self.num_inputs - 1:02d}'
            try:
                if dpg.does_item_exist(slot_tag):
                    dpg.delete_item(slot_tag)
                self.num_inputs -= 1
            except (SystemError, AttributeError):
                pass

    # ------------------------------------------------------------------
    # Callbacks
    # ------------------------------------------------------------------

    def _cb_policy_changed(self, sender, app_data, user_data=None):
        # Selecting a policy does not activate it: the user must press Load.
        if app_data != self._policy.name:
            self._policy_loaded = False
            self._refresh_load_button()
            self._set_status(f'[*] Press Load to activate {app_data}')

    def _cb_load_policy(self, sender=None, app_data=None, user_data=None):
        """Load (or reload) the selected policy with a fresh baseline."""
        self._policy = make_policy(self._current_policy_name())
        self._policy_loaded = True
        self._last_output = {}
        self._refresh_load_button()
        self._set_status(f'[*] {self._policy.name} loaded — READY')

    def _load_label(self):
        name = self._current_policy_name()
        return f'Reload {name}' if self._policy_loaded else f'Load {name}'

    def _refresh_load_button(self):
        try:
            if self._tag_load_btn and dpg.does_item_exist(self._tag_load_btn):
                dpg.configure_item(self._tag_load_btn, label=self._load_label())
        except (SystemError, AttributeError):
            pass

    def _cb_toggle_json_input(self, sender, app_data, user_data=None):
        self._show_json_input = not self._show_json_input
        try:
            dpg.configure_item(self._tag_json_input, show=self._show_json_input)
        except (SystemError, AttributeError):
            pass

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _set_status(self, text):
        try:
            dpg_set_value(self._tag_status, text)
        except (SystemError, AttributeError):
            pass

    def _read_int(self, item_tag, fallback):
        try:
            return int(dpg_get_value(item_tag))
        except (SystemError, AttributeError, TypeError, ValueError):
            return fallback

    def _current_policy_name(self):
        try:
            name = dpg_get_value(self._tag_policy)
        except (SystemError, AttributeError):
            name = None
        return name if name in _POLICY_CLASSES else POLICY_LAYA

    def _aggregate_inputs(self, connection_list, node_result_dict):
        aggregated = {}
        for i in range(self.num_inputs):
            slot_tag = self._slot_tag(i)
            for conn in connection_list:
                if conn[1] == slot_tag:
                    src_key = ':'.join(conn[0].split(':')[:2])
                    src_data = node_result_dict.get(src_key)
                    if isinstance(src_data, dict):
                        aggregated[f'input_{i}'] = src_data
                    break
        return aggregated

    def build_output(self, aggregated, sensitivity_pct, cooldown_s, now=None):
        """Run the policy and build the Super JSON consumed by the Ntfy node."""
        decision, action = self._policy.decide(
            aggregated, sensitivity_pct / 100.0, cooldown_s, now=now)
        actions = {'Ntfy': action} if action is not None else {}
        return {
            'agent': {'type': _AGENT_TYPE, 'policy': self._policy.name},
            'decision': decision,
            'actions': actions,
        }

    # ------------------------------------------------------------------
    # update()
    # ------------------------------------------------------------------

    def update(self, node_id, connection_list, node_image_dict, node_result_dict,
               node_audio_dict):
        aggregated = self._aggregate_inputs(connection_list, node_result_dict)
        self._refresh_json_input(aggregated)

        if not self._policy_loaded:
            self._set_status(
                f'[*] Press Load to activate {self._current_policy_name()}')
            return {'image': None, 'json': self._last_output, 'audio': None}

        if not aggregated:
            self._set_status('[*] READY — waiting for inputs')
            return {'image': None, 'json': self._last_output, 'audio': None}

        sensitivity_pct = self._read_int(self._tag_sensitivity,
                                         DEFAULT_SENSITIVITY_PCT)
        cooldown_s = self._read_int(self._tag_cooldown, DEFAULT_COOLDOWN_S)

        self._last_output = self.build_output(
            aggregated, sensitivity_pct, cooldown_s)

        action = self._last_output['actions'].get('Ntfy')
        if action:
            self._set_status(f"[!] {action['type'].upper()}: {action['message']}")
        else:
            suppressed = self._last_output['decision'].get('suppressed')
            self._set_status(f'[~] {suppressed}' if suppressed
                             else '[*] Nominal — no notification')

        return {'image': None, 'json': self._last_output, 'audio': None}

    def _refresh_json_input(self, aggregated):
        try:
            text = json.dumps(aggregated, indent=2, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(aggregated)
        if text == self._last_json_input_text:
            return
        self._last_json_input_text = text
        try:
            dpg_set_value(self._tag_json_input, text)
        except (SystemError, AttributeError):
            pass

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def close(self, node_id):
        self._policy.reset()

    def get_setting_dict(self, node_id):
        tag = self.tag_node_name
        pos = dpg.get_item_pos(tag)
        d = {
            'ver': self._ver,
            'pos': pos,
            'num_inputs': self.num_inputs,
            'show_json_input': self._show_json_input,
            'policy_loaded': self._policy_loaded,
        }
        for k in (self._tag_policy, self._tag_sensitivity, self._tag_cooldown):
            try:
                d[k] = dpg_get_value(k)
            except (SystemError, AttributeError):
                pass
        return d

    def set_setting_dict(self, node_id, setting_dict):
        wanted = int(setting_dict.get('num_inputs', self._NUM_INPUTS_DEFAULT))
        wanted = min(max(wanted, 1), self._MAX_INPUTS)
        for i in range(self.num_inputs, wanted):
            self._create_input_slot(self.tag_node_name, i)
        self.num_inputs = max(self.num_inputs, wanted)

        self._show_json_input = bool(setting_dict.get('show_json_input', True))
        try:
            dpg.configure_item(self._tag_json_input, show=self._show_json_input)
        except (SystemError, AttributeError):
            pass

        for k in (self._tag_policy, self._tag_sensitivity, self._tag_cooldown):
            if k in setting_dict:
                try:
                    dpg_set_value(k, setting_dict[k])
                except (SystemError, AttributeError):
                    pass
        if setting_dict.get('policy_loaded', False):
            self._cb_load_policy()
        else:
            self._policy_loaded = False
            self._refresh_load_button()
