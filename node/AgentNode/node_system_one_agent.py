#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""SystemOneAgent — fast, intuitive LLM agent driven by a selectable persona.

The agent reacts to the values of its JSON inputs like "System 1" thinking:
no rule table, no thresholds. The selected persona (*Policy* combo) is asked
to **guess**, from the variable names and values alone, what the sensors
mean, how serious the situation is and which of the wired action nodes should
be triggered — or that nothing should be sent at all.

    laya  — urban / retail / spatial-intelligence responder. Infers the
            meaning of each variable (temperature, decibels, particulate
            matter, lux, CO/CO2, AQI, footfall, ...), picks the severity
            (``low`` / ``default`` / ``high`` / ``urgent``) and the recipient
            among the available actions (pompiers, police, samu, mairie, ...).

The agent is action-agnostic: it discovers the action nodes wired to its
output (``get_tool_template()``), forwards their name, description and
``role`` (e.g. the Ntfy node *Role* field) to the LLM, and the LLM keys its
``actions`` with those identifiers.

Shares the AmbianceAgent engine (providers, model list, LLM thread, cooldown,
JSON parsing) and only specialises the persona prompt and the layout::

    Policy combo (laya) + Load / Unload button   <- Load starts the agent
    Provider combo / API key / Model combo
    Cooldown slider (s)
    JsonInput (collapsible)  <- aggregated input JSON
    Decision (collapsible)   <- the LLM assessment
    Actions: ...             <- wired action nodes discovered
    + Add Input / - Remove Input
    Status / JSON output
    Input 1..N

Output Super JSON::

    {"agent": {"type": "SystemOneAgent", "policy": "laya"},
     "decision": {"assessment": "...", "rationale": "...", "notify": true},
     "actions": {"pompiers": {"enabled": true, "type": "urgent",
                              "title": "...", "message": "..."}},
     "BOOL": true}

When laya decides to stay silent ``actions`` is empty and ``BOOL`` is false.
"""

import json
import threading

import dearpygui.dearpygui as dpg

from node_editor.util import dpg_get_value, dpg_set_value
from node.AgentNode.node_ambiance_agent import (
    PROVIDERS,
    PROVIDER_OPENROUTER,
    Node as AmbianceAgentNode,
)

_AGENT_TYPE = 'SystemOneAgent'

POLICY_LAYA = 'laya'
POLICIES = [POLICY_LAYA]

NOTIFICATION_TYPES = ['low', 'default', 'high', 'urgent']

DEFAULT_COOLDOWN_S = 5

# Persona prompts, one per policy. laya is deliberately free of thresholds:
# the model is expected to rely on its own world knowledge.
_PERSONAS = {
    POLICY_LAYA: (
        "You are laya, a fast and intuitive first responder for a city, a "
        "retail space or any instrumented place (spatial intelligence). "
        "You receive raw sensor readings as JSON: variable names and values, "
        "nothing else. Guess, like an expert would at a glance, what each "
        "variable measures from its name (temperature, decibels, particulate "
        "matter, luminosity, CO/CO2, air-quality index, footfall, humidity, "
        "...), whether the value is normal, concerning or dangerous for that "
        "kind of measurement and context, and which service should be told: "
        "firefighters (pompiers) for fire, smoke, gas, dangerous CO; police "
        "for noise disturbance, explosions, suspicious light or motion; "
        "emergency medical (samu) for life-threatening heat, cold or air; "
        "city hall / facility manager (mairie, gestionnaire) for comfort, "
        "lighting, ventilation or moderate pollution; prefecture for "
        "large-scale pollution episodes. Most readings are ordinary: in that "
        "case send NOTHING. Only notify when a reasonable responder would "
        "act. Choose the notification type among low, default, high, urgent "
        "according to how quickly someone must react. Be decisive and brief. "
        "Return ONLY a single valid JSON object matching the required schema "
        "— no markdown fences, no commentary."
    ),
}

_RESPONSE_SCHEMA = {
    "agent": {"type": _AGENT_TYPE, "policy": POLICY_LAYA},
    "decision": {
        "assessment": "<one sentence: what the sensors say>",
        "rationale": "<one sentence: why you notify or stay silent>",
        "notify": "<boolean>",
    },
    "actions": {
        "<action_key>": {
            "enabled": True,
            "type": "<low | default | high | urgent>",
            "title": "<short title>",
            "message": "<one-line message for the recipient, same language as variable names>",
        }
    },
}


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


class Node(AmbianceAgentNode):
    _ver = '0.0.2'
    node_label = _AGENT_TYPE
    node_tag = _AGENT_TYPE

    _NUM_INPUTS_DEFAULT = 1

    def __init__(self):
        super().__init__()
        self.num_inputs = self._NUM_INPUTS_DEFAULT
        self._cooldown_s = DEFAULT_COOLDOWN_S
        self._policy_name = POLICY_LAYA
        self._parent = None
        self._tag_policy = None
        self._tag_load_btn = None
        self._tag_json_input = None
        self._tag_tools = None
        self._show_json_input = True
        self._show_summary = True
        self._last_json_input_text = None
        self._last_tools_text = None
        self._last_tools = []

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
        self._node_id = node_id

        self._tag_policy = tag + ':PolicyValue'
        self._tag_load_btn = tag + ':LoadPolicyBtn'
        self._tag_startstop = None
        self._tag_cooldown = tag + ':CooldownValue'
        self._tag_provider = tag + ':ProviderValue'
        self._tag_apikey = tag + ':ApiKeyValue'
        self._tag_model = tag + ':ModelValue'
        self._tag_prompt = tag + ':PromptValue'
        self._tag_description = tag + ':DescriptionValue'
        self._tag_summary = tag + ':SummaryValue'
        self._tag_json_input = tag + ':JsonInputValue'
        self._tag_tools = tag + ':ToolsValue'
        self._tag_status = tag + ':StatusValue'

        tag_out = tag + ':' + self.TYPE_JSON + ':Output01'
        self._tag_out_val = tag + ':' + self.TYPE_JSON + ':Output01Value'

        self._available_models = []
        threading.Thread(target=self._bg_fetch_models, daemon=True).start()

        with dpg.node(tag=tag, parent=parent, label=self.node_label, pos=pos):

            # ── Policy + Load ────────────────────────────────────────────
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

            # ── Provider / API key / Model ───────────────────────────────
            with dpg.node_attribute(
                tag=tag + ':ProviderAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_combo(
                    tag=self._tag_provider,
                    label='Provider',
                    items=PROVIDERS,
                    default_value=PROVIDER_OPENROUTER,
                    width=w - 70,
                    callback=self._cb_provider_changed,
                )
            with dpg.node_attribute(
                tag=tag + ':ApiKeyAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_input_text(
                    tag=self._tag_apikey,
                    hint=self._APIKEY_HINTS[PROVIDER_OPENROUTER],
                    width=w,
                    password=True,
                )
            with dpg.node_attribute(
                tag=tag + ':ModelAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_combo(
                    tag=self._tag_model,
                    label='Model',
                    items=self._available_models,
                    default_value='',
                    width=w - 70,
                )
                dpg.add_button(label='Scan models', width=w,
                               callback=self._cb_scan_models)

            # ── Cooldown ─────────────────────────────────────────────────
            with dpg.node_attribute(
                tag=tag + ':CooldownAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_slider_int(
                    tag=self._tag_cooldown,
                    label='Cooldown (s)',
                    default_value=self._cooldown_s,
                    min_value=1,
                    max_value=300,
                    width=w - 110,
                )

            # ── JsonInput (collapsible) ──────────────────────────────────
            with dpg.node_attribute(
                tag=tag + ':JsonInputAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_button(label='JsonInput', width=w,
                               callback=self._cb_toggle_json_input)
                dpg.add_input_text(
                    tag=self._tag_json_input,
                    default_value='',
                    multiline=True,
                    width=w,
                    height=90,
                    readonly=True,
                    show=self._show_json_input,
                )
                # Hidden fields used by the parent engine.
                dpg.add_input_text(tag=self._tag_prompt, default_value='',
                                   width=w, show=False)
                dpg.add_input_text(tag=self._tag_description, default_value='',
                                   multiline=True, width=w, height=40, show=False)

            # ── Decision (collapsible) ───────────────────────────────────
            with dpg.node_attribute(
                tag=tag + ':SummaryAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_button(label='Decision', width=w,
                               callback=self._cb_toggle_summary)
                dpg.add_input_text(
                    tag=self._tag_summary,
                    default_value='',
                    multiline=True,
                    width=w,
                    height=90,
                    readonly=True,
                    show=self._show_summary,
                )

            # ── Discovered actions ───────────────────────────────────────
            with dpg.node_attribute(
                tag=tag + ':ToolsAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_text(tag=self._tag_tools,
                             default_value='Actions: (none wired)')

            # ── Add / Remove input ───────────────────────────────────────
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

            # ── Status / output ──────────────────────────────────────────
            with dpg.node_attribute(
                tag=tag + ':StatusAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_text(tag=self._tag_status,
                             default_value='[*] Press Load to start laya')

            with dpg.node_attribute(
                tag=tag_out,
                attribute_type=dpg.mvNode_Attr_Output,
            ):
                dpg.add_text(tag=self._tag_out_val, default_value='JSON Output')

            for i in range(self.num_inputs):
                self._create_input_slot(tag, parent, i)

        return self

    # ------------------------------------------------------------------
    # Policy / Load button
    # ------------------------------------------------------------------

    def _current_policy_name(self):
        try:
            name = dpg_get_value(self._tag_policy)
        except (SystemError, AttributeError):
            name = None
        return name if name in _PERSONAS else POLICY_LAYA

    def _load_label(self):
        name = self._current_policy_name()
        return f'Unload {name}' if self._execute_active else f'Load {name}'

    def _update_startstop_ui(self):
        try:
            if self._tag_load_btn and dpg.does_item_exist(self._tag_load_btn):
                dpg.configure_item(self._tag_load_btn, label=self._load_label())
        except (SystemError, AttributeError):
            pass

    def _cb_policy_changed(self, sender, app_data, user_data=None):
        # Selecting a persona does not activate it: the user must press Load.
        if app_data != self._policy_name and self._execute_active:
            self._cb_startstop(None, None)
        self._policy_name = app_data if app_data in _PERSONAS else POLICY_LAYA
        self._last_input_hash = None
        self._update_startstop_ui()
        self._set_status(f'[*] Press Load to start {self._policy_name}')

    def _cb_load_policy(self, sender=None, app_data=None, user_data=None):
        """Load = start the persona (fresh state); Unload = stop it."""
        self._policy_name = self._current_policy_name()
        if not self._execute_active:
            self._last_input_hash = None
            self._last_output = {}
            self._cb_startstop(None, None)
            self._set_status(f'[*] {self._policy_name} loaded — READY')
        else:
            self._cb_startstop(None, None)
            self._set_status(f'[*] Press Load to start {self._policy_name}')
        self._update_startstop_ui()

    def _cb_toggle_json_input(self, sender=None, app_data=None, user_data=None):
        self._show_json_input = not self._show_json_input
        self._set_show(self._tag_json_input, self._show_json_input)

    def _cb_toggle_summary(self, sender=None, app_data=None, user_data=None):
        self._show_summary = not self._show_summary
        self._set_show(self._tag_summary, self._show_summary)

    @staticmethod
    def _set_show(item_tag, show):
        try:
            if item_tag and dpg.does_item_exist(item_tag):
                dpg.configure_item(item_tag, show=show)
        except (SystemError, AttributeError):
            pass

    # ------------------------------------------------------------------
    # LLM prompt — the persona guesses, no rules
    # ------------------------------------------------------------------

    @staticmethod
    def describe_actions(tools):
        """Describe the wired action nodes so the LLM can address them.

        Each entry carries the ``key`` the LLM must use in ``actions``: the
        node ``role`` when it declares one, otherwise its ``tool_name``.
        """
        described = []
        for tool in tools or []:
            if not isinstance(tool, dict):
                continue
            name = tool.get('tool_name') or 'action'
            role = str(tool.get('role') or '').strip().lower()
            described.append({
                'key': role or name,
                'tool': name,
                'role': role or None,
                'description': tool.get('description', ''),
                'parameters': tool.get('parameters', {}),
            })
        return described

    def _build_messages(self, data, prompt, tools):
        persona = _PERSONAS.get(self._policy_name, _PERSONAS[POLICY_LAYA])
        actions = self.describe_actions(tools)
        keys = [a['key'] for a in actions]
        schema = json.loads(json.dumps(_RESPONSE_SCHEMA))
        schema['agent']['policy'] = self._policy_name
        if keys:
            template = schema['actions'].pop('<action_key>')
            for key in keys:
                schema['actions'][key] = template
        user_content = {
            'sensor_data': data,
            'available_actions': actions,
            'response_schema': schema,
            'instruction': (
                'Infer what each variable measures from its name and value. '
                'Decide whether anyone must be notified. '
                + ('Use ONLY these action keys: ' + ', '.join(keys) + '. '
                   'Address an action only if its role (or tool) is the right '
                   'recipient for what you detected; leave the others out. '
                   if keys else
                   'No action node is wired: key actions by the recipient role '
                   'you would notify (pompiers, police, samu, mairie, '
                   'gestionnaire, prefecture). ')
                + 'If nothing deserves a notification, return "actions": {} '
                  'and "notify": false. For a Text2Speech action also add a '
                  '"text" field. Return a single JSON object matching '
                  'response_schema exactly.'
            ),
        }
        if prompt:
            user_content['user_prompt'] = prompt
        return [
            {'role': 'system', 'content': persona},
            {'role': 'user', 'content': json.dumps(user_content, ensure_ascii=False)},
        ]

    @staticmethod
    def _parse_llm_response(text):
        """Parse the LLM JSON and normalise it into the Super JSON layout."""
        parsed = AmbianceAgentNode._parse_llm_response(text)
        if not isinstance(parsed, dict):
            return None
        actions = parsed.get('actions')
        if not isinstance(actions, dict):
            actions = {}
        actions = {
            str(key): value for key, value in actions.items()
            if isinstance(value, dict) and value.get('enabled', True)
        }
        for value in actions.values():
            if value.get('type') not in NOTIFICATION_TYPES:
                value['type'] = 'default'
            value['enabled'] = True
        decision = parsed.get('decision')
        if not isinstance(decision, dict):
            decision = {}
        # The parent engine turns 'description' into a Text2Speech action;
        # keep the rationale inside 'decision' instead.
        description = parsed.pop('description', None)
        if description and 'rationale' not in decision:
            decision['rationale'] = description
        decision['notify'] = bool(actions)
        agent = parsed.get('agent') if isinstance(parsed.get('agent'), dict) else {}
        agent['type'] = _AGENT_TYPE
        return {
            'agent': agent,
            'decision': decision,
            'actions': actions,
            'BOOL': bool(actions),
        }

    # ------------------------------------------------------------------
    # update()
    # ------------------------------------------------------------------

    def update(self, node_id, connection_list, node_image_dict, node_result_dict,
               node_audio_dict):
        aggregated = {}
        tag = self.tag_node_name
        for i in range(self.num_inputs):
            slot_tag = tag + ':' + self.TYPE_JSON + f':Input{i:02d}'
            for conn in connection_list:
                if conn[1] == slot_tag:
                    src_key = ':'.join(conn[0].split(':')[:2])
                    src_data = node_result_dict.get(src_key)
                    if isinstance(src_data, dict):
                        aggregated[f'input_{i}'] = src_data
                    break
        self._refresh_json_input(aggregated)

        self._last_tools = self._discover_tools(node_result_dict)
        self._refresh_tools_text(self._last_tools)

        if not self._execute_active:
            self._set_status(f'[*] Press Load to start {self._policy_name}')
            return {'image': None, 'json': self._last_output, 'audio': None}

        result = super().update(node_id, connection_list, node_image_dict,
                                node_result_dict, node_audio_dict)
        if isinstance(self._last_output, dict) and self._last_output.get('actions'):
            self._refresh_action_status()
        return result

    def _refresh_action_status(self):
        if self._state != 'COOLDOWN':
            return
        actions = self._last_output.get('actions', {})
        if not actions:
            return
        key, action = next(iter(actions.items()))
        text = f"[!] {action.get('type', 'default').upper()} -> {', '.join(actions)}"
        message = action.get('message')
        if message:
            text += f' : {message}'
        self._set_status(text)

    def _refresh_tools_text(self, tools):
        names = []
        for action in self.describe_actions(tools):
            names.append(f"{action['tool']}[{action['role']}]"
                         if action['role'] else action['tool'])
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

    def get_setting_dict(self, node_id):
        d = super().get_setting_dict(node_id)
        d['policy'] = self._policy_name
        d['show_json_input'] = self._show_json_input
        d['show_summary'] = self._show_summary
        try:
            d[self._tag_policy] = dpg_get_value(self._tag_policy)
        except (SystemError, AttributeError):
            pass
        return d

    def set_setting_dict(self, node_id, setting_dict):
        wanted = int(setting_dict.get('num_inputs', self._NUM_INPUTS_DEFAULT))
        for i in range(self.num_inputs, min(max(wanted, 1), self._MAX_INPUTS)):
            self._create_input_slot(self.tag_node_name, self._parent, i)
        super().set_setting_dict(node_id, setting_dict)
        self.num_inputs = max(self.num_inputs, min(max(wanted, 1), self._MAX_INPUTS))
        self._policy_name = setting_dict.get('policy', POLICY_LAYA)
        if self._policy_name not in _PERSONAS:
            self._policy_name = POLICY_LAYA
        if self._tag_policy in setting_dict:
            try:
                dpg_set_value(self._tag_policy, setting_dict[self._tag_policy])
            except (SystemError, AttributeError):
                pass
        self._show_json_input = bool(setting_dict.get('show_json_input', True))
        self._show_summary = bool(setting_dict.get('show_summary', True))
        self._set_show(self._tag_json_input, self._show_json_input)
        self._set_show(self._tag_summary, self._show_summary)
        self._update_startstop_ui()
