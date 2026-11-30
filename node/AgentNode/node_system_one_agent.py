#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""SystemOneAgent — fast, reactive (no LLM) agent driven by a selectable policy.

Unlike the LLM agents (Ambiance / Security), this agent reacts instantly to the
values of its JSON inputs, "System 1" style. The behaviour is picked through
the *Policy* combo box; the first policy is ``laya``:

    laya  — watches every numeric variable of the connected inputs. Known
            domains (temperature, noise dB, PM, lux, CO, CO2, AQI, gas) are
            scored against a rule table (``LAYA_RULES``) that gives the
            severity (``low`` / ``default`` / ``high`` / ``urgent``), the
            recipients (pompiers, police, samu, mairie, ...) and a reason;
            unknown variables fall back to a deviation-from-baseline
            heuristic. It may decide to send nothing.

The agent is action-agnostic: it discovers the action nodes wired to its
output (``get_tool_template()``), reads their ``role`` and dispatches each
alert only to the nodes serving one of the alert's roles (see
``dispatch_alerts``).

Layout::

    Policy combo (laya) + Load button  <- the policy runs only once loaded
    Sensitivity slider (%)    <- minimum deviation that triggers a notification
    Cooldown slider (s)       <- minimum delay between two notifications
    JsonInput  (collapsible)  <- aggregated input JSON
    + Add Input / - Remove Input
    Status / JSON output
    Input 1..N

Output Super JSON (consumed by Ntfy / Text2Speech / Buzzer...)::

    {"agent": {"type": "SystemOneAgent", "policy": "laya"},
     "decision": {...},
     "alerts": [{"variable": "temp1_celsius", "type": "urgent",
                 "roles": ["pompiers"], "reason": "départ de feu probable", ...}],
     "actions": {"pompiers": {"enabled": true, "type": "urgent", "title": ...,
                              "message": "temp1_celsius = 70.0 °C — départ de feu probable"},
                 "Ntfy": {...}},
     "BOOL": true}

When the policy decides to stay silent, ``actions`` is empty and ``BOOL`` is
false.
"""

import json
import re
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

# Recipient roles understood by laya. Action nodes declare the role they serve
# (e.g. the Ntfy node "Role" field); ``ANY_ROLE`` matches every action node.
ANY_ROLE = '*'
ROLE_POMPIERS = 'pompiers'
ROLE_POLICE = 'police'
ROLE_SAMU = 'samu'
ROLE_MAIRIE = 'mairie'
ROLE_GESTIONNAIRE = 'gestionnaire'
ROLE_PREFECTURE = 'prefecture'
KNOWN_ROLES = [ROLE_POMPIERS, ROLE_POLICE, ROLE_SAMU, ROLE_MAIRIE,
               ROLE_GESTIONNAIRE, ROLE_PREFECTURE]

# ---------------------------------------------------------------------------
# laya rule table — one entry per sensor domain.
#
# ``match``  regex applied to the variable name (case-insensitive)
# ``levels`` evaluated top-down, first hit wins. Each level is either absolute
#            (``min`` / ``max`` bounds on the value) or relative (``ratio``:
#            deviation from the moving baseline, e.g. 3.0 = +300 %).
#
# Reference thresholds: Météo-France canicule / grand froid, WHO noise (85 dB
# prolonged exposure) and air-quality (PM2.5 24 h = 15 µg/m³) guidelines, EU
# PM10 information (50) / alert (80) thresholds, NIOSH CO limits, ASHRAE CO2.
# ---------------------------------------------------------------------------
LAYA_RULES = [
    {
        'domain': 'temperature', 'unit': '°C',
        'match': r'temp|celsius|°c|thermo',
        'levels': [
            {'min': 60, 'type': 'urgent', 'roles': [ROLE_POMPIERS],
             'reason': 'départ de feu probable'},
            {'min': 45, 'type': 'high', 'roles': [ROLE_POMPIERS, ROLE_MAIRIE],
             'reason': 'chaleur extrême / risque incendie'},
            {'min': 35, 'type': 'default', 'roles': [ROLE_MAIRIE, ROLE_SAMU],
             'reason': 'vigilance canicule'},
            {'max': -5, 'type': 'high', 'roles': [ROLE_MAIRIE, ROLE_SAMU],
             'reason': 'grand froid'},
            {'max': 2, 'type': 'low', 'roles': [ROLE_MAIRIE],
             'reason': 'risque de gel'},
        ],
    },
    {
        'domain': 'noise', 'unit': 'dB',
        'match': r'\bdb\b|decibel|décibel|noise|bruit|sound_level|spl',
        'levels': [
            {'min': 120, 'type': 'urgent', 'roles': [ROLE_POMPIERS, ROLE_POLICE],
             'reason': 'détonation / explosion'},
            {'min': 100, 'type': 'high', 'roles': [ROLE_POLICE],
             'reason': 'tapage ou nuisance sonore grave'},
            {'min': 85, 'type': 'default', 'roles': [ROLE_POLICE, ROLE_MAIRIE],
             'reason': 'dépassement du seuil OMS (85 dB)'},
            {'min': 70, 'type': 'low', 'roles': [ROLE_MAIRIE],
             'reason': 'bruit ambiant élevé'},
        ],
    },
    {
        'domain': 'particulate_matter', 'unit': 'µg/m³',
        'match': r'pm_?2|pm_?10|pollution|particul',
        'levels': [
            {'min': 250, 'type': 'urgent', 'roles': [ROLE_POMPIERS, ROLE_PREFECTURE],
             'reason': 'pic majeur de particules (fumées ?)'},
            {'min': 80, 'type': 'high', 'roles': [ROLE_PREFECTURE, ROLE_MAIRIE],
             'reason': "seuil d'alerte PM10 (80 µg/m³)"},
            {'min': 50, 'type': 'default', 'roles': [ROLE_MAIRIE],
             'reason': "seuil d'information PM10 (50 µg/m³)"},
            {'min': 15, 'type': 'low', 'roles': [ROLE_MAIRIE],
             'reason': 'au-dessus de la ligne directrice OMS PM2.5 (15 µg/m³)'},
        ],
    },
    {
        'domain': 'luminosity', 'unit': 'lux',
        'match': r'lux|lumin|brightness|light_level|éclair|eclair',
        'levels': [
            {'ratio': 3.0, 'type': 'high', 'roles': [ROLE_POLICE],
             'reason': 'variation lumineuse brutale (projecteur, intrusion)'},
            {'max': 1, 'type': 'default', 'roles': [ROLE_MAIRIE],
             'reason': 'zone plongée dans le noir'},
            {'max': 10, 'type': 'low', 'roles': [ROLE_MAIRIE],
             'reason': 'éclairage public insuffisant'},
        ],
    },
    {
        'domain': 'carbon_monoxide', 'unit': 'ppm',
        'match': r'(^|_)co($|_)|monoxyde|carbon_monoxide',
        'levels': [
            {'min': 200, 'type': 'urgent', 'roles': [ROLE_POMPIERS, ROLE_SAMU],
             'reason': 'CO dangereux : évacuer'},
            {'min': 50, 'type': 'high', 'roles': [ROLE_POMPIERS],
             'reason': 'CO élevé'},
            {'min': 35, 'type': 'default', 'roles': [ROLE_GESTIONNAIRE],
             'reason': 'CO au-dessus de la limite NIOSH 1 h'},
            {'min': 9, 'type': 'low', 'roles': [ROLE_GESTIONNAIRE],
             'reason': 'CO détectable : vérifier la ventilation'},
        ],
    },
    {
        'domain': 'carbon_dioxide', 'unit': 'ppm',
        'match': r'co2|carbon_dioxide',
        'levels': [
            {'min': 5000, 'type': 'urgent', 'roles': [ROLE_POMPIERS, ROLE_GESTIONNAIRE],
             'reason': 'CO2 dangereux : évacuer'},
            {'min': 2000, 'type': 'high', 'roles': [ROLE_GESTIONNAIRE],
             'reason': 'ventilation insuffisante'},
            {'min': 1000, 'type': 'low', 'roles': [ROLE_GESTIONNAIRE],
             'reason': 'aérer la pièce'},
        ],
    },
    {
        'domain': 'air_quality_index', 'unit': 'AQI',
        'match': r'aqi|air_quality|iqa|atmo',
        'levels': [
            {'min': 300, 'type': 'urgent', 'roles': [ROLE_SAMU, ROLE_PREFECTURE],
             'reason': "qualité de l'air dangereuse"},
            {'min': 200, 'type': 'high', 'roles': [ROLE_PREFECTURE, ROLE_MAIRIE],
             'reason': "qualité de l'air très mauvaise"},
            {'min': 150, 'type': 'default', 'roles': [ROLE_MAIRIE],
             'reason': "qualité de l'air mauvaise"},
            {'min': 100, 'type': 'low', 'roles': [ROLE_MAIRIE],
             'reason': 'personnes sensibles : limiter les efforts'},
        ],
    },
    {
        'domain': 'gas', 'unit': 'ppm',
        'match': r'gas|gaz|methane|lpg|smoke|fumee|fumée',
        'levels': [
            {'min': 1000, 'type': 'urgent', 'roles': [ROLE_POMPIERS],
             'reason': 'fuite de gaz / fumée : danger immédiat'},
            {'min': 300, 'type': 'high', 'roles': [ROLE_POMPIERS, ROLE_GESTIONNAIRE],
             'reason': 'présence de gaz anormale'},
            {'min': 100, 'type': 'low', 'roles': [ROLE_GESTIONNAIRE],
             'reason': 'traces de gaz'},
        ],
    },
]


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


def find_rule(variable_name, rules=None):
    """Return the first domain rule whose ``match`` fits ``variable_name``."""
    for rule in rules if rules is not None else LAYA_RULES:
        if re.search(rule['match'], variable_name, re.IGNORECASE):
            return rule
    return None


def severity_rank(level):
    return NOTIFICATION_TYPES.index(level)


class LayaPolicy:
    """Rule table + deviation-from-baseline heuristic.

    For each numeric variable:

    1. If a domain rule matches the variable name (``LAYA_RULES``), its
       levels are evaluated: absolute bounds (``min`` / ``max``) or relative
       deviation (``ratio``) from the moving baseline. The level gives the
       notification type, the recipient roles and a reason.
    2. Otherwise the generic deviation heuristic applies: the relative
       deviation ``|v - baseline| / max(|baseline|, 1)`` is compared to the
       sensitivity ``s`` (``< s`` nothing, ``< 2.5 s`` low, ``< 5 s`` default,
       ``< 10 s`` high, else urgent) and the alert is addressed to any role.

    The baseline keeps adapting (habituation). A per-variable cooldown avoids
    flooding; a more severe type bypasses the cooldown.
    """

    name = POLICY_LAYA

    def __init__(self, alpha=0.1, rules=None):
        self.alpha = alpha
        self.rules = rules if rules is not None else LAYA_RULES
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

    @staticmethod
    def _match_rule_level(rule, value, ratio):
        for level in rule['levels']:
            if 'ratio' in level:
                if ratio is not None and ratio >= level['ratio']:
                    return level
            elif 'min' in level and value >= level['min']:
                return level
            elif 'max' in level and value <= level['max']:
                return level
        return None

    def _evaluate(self, var_name, value, baseline, sensitivity):
        """Return an alert dict (without cooldown handling) or ``None``."""
        ratio = None
        delta = 0.0
        if baseline is not None:
            delta = value - baseline
            ratio = abs(delta) / max(abs(baseline), 1.0)

        rule = find_rule(var_name, self.rules)
        if rule is not None:
            level = self._match_rule_level(rule, value, ratio)
            if level is None:
                return None
            unit = rule.get('unit', '')
            message = f"{var_name} = {value:.1f} {unit}".rstrip() + f" — {level['reason']}"
            return {
                'variable': var_name, 'value': value, 'domain': rule['domain'],
                'type': level['type'], 'roles': list(level['roles']),
                'reason': level['reason'], 'message': message,
            }

        if ratio is None:
            return None
        level = self.classify(ratio, sensitivity)
        if level is None:
            return None
        direction = 'rose' if delta > 0 else 'fell'
        sign = '+' if delta > 0 else '-'
        message = (f"{var_name} {direction} to {value:.1f} "
                   f"({sign}{ratio * 100:.0f}% vs {baseline:.1f})")
        return {
            'variable': var_name, 'value': value, 'domain': 'generic',
            'type': level, 'roles': [ANY_ROLE],
            'reason': f'deviation {ratio * 100:.0f}% from baseline',
            'message': message,
        }

    def decide(self, aggregated, sensitivity, cooldown_s, now=None):
        """Return ``(decision, alerts)``; ``alerts`` is sorted most severe first."""
        if now is None:
            now = time.time()

        observations = []
        alerts = []
        for input_name, data in sorted(aggregated.items()):
            for var_name, value in numeric_items(data).items():
                baseline = self._update_baseline(var_name, value)
                alert = self._evaluate(var_name, value, baseline, sensitivity)
                observation = {
                    'variable': var_name, 'value': round(value, 2),
                    'source': input_name,
                    'level': alert['type'] if alert else None,
                }
                if baseline is not None:
                    observation['baseline'] = round(baseline, 2)
                observations.append(observation)
                if alert is None:
                    continue

                rank = severity_rank(alert['type'])
                previous = self.last_notified.get(var_name)
                if previous is not None:
                    elapsed = now - previous['time']
                    if elapsed < cooldown_s and rank <= previous['rank']:
                        observation['suppressed'] = (
                            f'cooldown ({int(cooldown_s - elapsed)} s left)')
                        continue
                self.last_notified[var_name] = {'time': now, 'rank': rank}
                alert['title'] = f"{alert['type'].upper()} · {var_name}"
                alert['tags'] = ['warning'] if rank >= 2 else ['information_source']
                alerts.append(alert)

        alerts.sort(key=lambda a: severity_rank(a['type']), reverse=True)
        decision = {
            'policy': self.name,
            'observations': observations,
            'notify': bool(alerts),
        }
        suppressed = [o for o in observations if o.get('suppressed')]
        if suppressed:
            decision['suppressed'] = (
                f"{suppressed[0]['variable']} in {suppressed[0]['suppressed']}")
        if alerts:
            decision['selected'] = alerts[0]['variable']
            decision['type'] = alerts[0]['type']
            decision['roles'] = sorted({r for a in alerts for r in a['roles']})
        return decision, alerts


def dispatch_alerts(alerts, tools):
    """Map ``alerts`` onto the wired action nodes, agnostically.

    ``tools`` are the templates returned by ``get_tool_template()`` of the
    action nodes connected to the agent output. Each tool is addressed by its
    ``role`` (if declared) or its ``tool_name``. A tool with a role only gets
    alerts targeting that role (or ``ANY_ROLE``); a tool without a role gets
    the most severe alert. When no tool is discovered the actions are keyed by
    recipient role so that any action node can still pick them up.
    """
    actions = {}
    if not alerts:
        return actions

    def payload(alert, tool_name=None):
        data = {
            'enabled': True,
            'type': alert['type'],
            'severity': alert['type'],
            'title': alert['title'],
            'message': alert['message'],
            'text': alert['message'],
            'tags': alert.get('tags', []),
            'variable': alert['variable'],
            'value': alert['value'],
            'domain': alert['domain'],
            'reason': alert['reason'],
            'roles': alert['roles'],
        }
        if tool_name == 'Text2Speech':
            data['text'] = f"{alert['reason']}. {alert['message']}"
        return data

    if not tools:
        for alert in alerts:
            for role in alert['roles']:
                key = 'Ntfy' if role == ANY_ROLE else role
                actions.setdefault(key, payload(alert))
        actions.setdefault('Ntfy', payload(alerts[0]))
        return actions

    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool_name = tool.get('tool_name') or 'action'
        role = str(tool.get('role') or '').strip().lower()
        key = role or tool_name
        if key in actions:
            continue
        for alert in alerts:
            roles = alert['roles']
            if role and role not in roles and ANY_ROLE not in roles:
                continue
            actions[key] = payload(alert, tool_name)
            break
    return actions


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
        self._tag_tools = None
        self._last_tools_text = None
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
        self._tag_tools = tag + ':ToolsValue'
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
                tag=tag + ':ToolsAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_text(tag=self._tag_tools,
                             default_value='Actions: (none wired)')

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

    def discover_tools(self, node_result_dict):
        """Return the tool templates of the action nodes wired to the output."""
        tools = []
        seen = set()
        out_tag = self.tag_node_name + ':' + self.TYPE_JSON + ':Output01'
        node_link_list = getattr(node_result_dict, '_node_link_list', None) or []
        node_instances = getattr(node_result_dict, '_node_instances', None)
        if not hasattr(node_instances, 'get'):
            return tools
        for link in node_link_list:
            src, dst = str(link[0]), str(link[1])
            if not src.startswith(out_tag):
                continue
            child_id = ':'.join(dst.split(':')[:2])
            if child_id in seen:
                continue
            seen.add(child_id)
            child = node_instances.get(child_id)
            if child is None or not hasattr(child, 'get_tool_template'):
                continue
            try:
                template = child.get_tool_template()
            except Exception:  # noqa: BLE001 — third-party node code
                continue
            if isinstance(template, dict):
                tools.append(template)
        return tools

    def build_output(self, aggregated, sensitivity_pct, cooldown_s, tools=None,
                     now=None):
        """Run the policy and dispatch its alerts onto the wired actions."""
        decision, alerts = self._policy.decide(
            aggregated, sensitivity_pct / 100.0, cooldown_s, now=now)
        actions = dispatch_alerts(alerts, tools or [])
        return {
            'agent': {'type': _AGENT_TYPE, 'policy': self._policy.name},
            'decision': decision,
            'alerts': alerts,
            'actions': actions,
            'BOOL': bool(alerts),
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

        tools = self.discover_tools(node_result_dict)
        self._refresh_tools_text(tools)
        self._last_output = self.build_output(
            aggregated, sensitivity_pct, cooldown_s, tools)

        alerts = self._last_output['alerts']
        if alerts:
            targets = ', '.join(self._last_output['actions']) or 'no action wired'
            self._set_status(
                f"[!] {alerts[0]['type'].upper()}: {alerts[0]['message']}"
                f" -> {targets}")
        else:
            suppressed = self._last_output['decision'].get('suppressed')
            self._set_status(f'[~] {suppressed}' if suppressed
                             else '[*] Nominal — no notification')

        return {'image': None, 'json': self._last_output, 'audio': None}

    def _refresh_tools_text(self, tools):
        names = []
        for tool in tools:
            role = tool.get('role')
            name = tool.get('tool_name', 'action')
            names.append(f'{name}[{role}]' if role else name)
        text = 'Actions: ' + (', '.join(names) if names else '(none wired)')
        if text == self._last_tools_text:
            return
        self._last_tools_text = text
        try:
            dpg_set_value(self._tag_tools, text)
        except (SystemError, AttributeError):
            pass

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
