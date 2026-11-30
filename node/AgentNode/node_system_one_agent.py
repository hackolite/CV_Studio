#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""SystemOneAgent — fast, intuitive agent driven by a *local* LLM (laya).

No cloud provider, no API key, no rule table. The *Policy* combo selects the
local model persona (``laya``) and the **Load** button actually loads it:

* **local (transformers)** — ``Model`` is a directory or a model id already
  present on disk (HF cache); loaded in-process with ``transformers``
  (``AutoModelForCausalLM``), the same way the TinyBERT node loads its model.
* **server (Ollama / llama.cpp / LM Studio)** — ``Model`` is the model name
  served by a local OpenAI-compatible endpoint (``Server URL``, default
  ``http://localhost:11434/v1``). Load only checks the server answers.

Once loaded, every *Cooldown* seconds the agent sends the raw input JSON plus
the list of wired action nodes to laya and asks her to **guess** what each
variable measures, how serious it is and which recipient (role of the Ntfy
nodes: pompiers, police, samu, mairie, ...) must be notified — or nothing.

Output Super JSON::

    {"agent": {"type": "SystemOneAgent", "policy": "laya"},
     "decision": {"assessment": "...", "rationale": "...", "notify": true},
     "actions": {"pompiers": {"enabled": true, "type": "urgent",
                              "title": "...", "message": "..."}},
     "BOOL": true}

When laya decides to stay silent ``actions`` is empty and ``BOOL`` is false.
"""

import json
import queue
import re
import threading
import time

import dearpygui.dearpygui as dpg

from node_editor.util import dpg_get_value, dpg_set_value
from node.basenode import Node as BaseNode

_AGENT_TYPE = 'SystemOneAgent'

POLICY_LAYA = 'laya'
POLICIES = [POLICY_LAYA]

BACKEND_LOCAL = 'local (transformers)'
BACKEND_SERVER = 'server (Ollama / llama.cpp)'
BACKENDS = [BACKEND_LOCAL, BACKEND_SERVER]

DEFAULT_MODEL = 'laya'
DEFAULT_SERVER_URL = 'http://localhost:11434/v1'
DEFAULT_COOLDOWN_S = 5
MAX_NEW_TOKENS = 256
SERVER_TIMEOUT_S = 120

NOTIFICATION_TYPES = ['low', 'default', 'high', 'urgent']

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

# Module-level cache so several agents (or a reload) reuse the same weights.
_MODEL_CACHE = {}
_MODEL_CACHE_LOCK = threading.Lock()


# ----------------------------------------------------------------------
# Local backends (run in worker threads)
# ----------------------------------------------------------------------

def _load_transformers_model(model_path):
    """Load (or fetch from cache) a causal LM with ``transformers``."""
    with _MODEL_CACHE_LOCK:
        if model_path in _MODEL_CACHE:
            return _MODEL_CACHE[model_path]
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(model_path, local_files_only=True)
    device = 'cuda' if torch.cuda.is_available() else 'cpu'
    model = AutoModelForCausalLM.from_pretrained(
        model_path,
        local_files_only=True,
        torch_dtype=torch.float16 if device == 'cuda' else torch.float32,
    ).to(device)
    model.eval()
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token
    bundle = {'tokenizer': tokenizer, 'model': model, 'device': device}
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE[model_path] = bundle
    return bundle


def _messages_to_prompt(tokenizer, messages):
    """Use the model chat template when it has one, else a plain transcript."""
    template = getattr(tokenizer, 'chat_template', None)
    if template:
        return tokenizer.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True)
    lines = [f"{m['role'].upper()}: {m['content']}" for m in messages]
    lines.append('ASSISTANT:')
    return '\n'.join(lines)


def _transformers_generate(bundle, messages):
    import torch

    tokenizer, model = bundle['tokenizer'], bundle['model']
    prompt = _messages_to_prompt(tokenizer, messages)
    inputs = tokenizer(prompt, return_tensors='pt').to(bundle['device'])
    with torch.no_grad():
        output = model.generate(
            **inputs,
            max_new_tokens=MAX_NEW_TOKENS,
            do_sample=False,
            pad_token_id=tokenizer.pad_token_id,
        )
    generated = output[0][inputs['input_ids'].shape[-1]:]
    return tokenizer.decode(generated, skip_special_tokens=True)


def _server_ping(server_url):
    import requests

    response = requests.get(server_url.rstrip('/') + '/models', timeout=5)
    response.raise_for_status()
    return [m.get('id') for m in response.json().get('data', [])
            if isinstance(m, dict)]


def _server_generate(server_url, model_name, messages):
    import requests

    response = requests.post(
        server_url.rstrip('/') + '/chat/completions',
        json={
            'model': model_name,
            'messages': messages,
            'temperature': 0,
            'max_tokens': MAX_NEW_TOKENS,
            'stream': False,
        },
        timeout=SERVER_TIMEOUT_S,
    )
    response.raise_for_status()
    choices = response.json().get('choices') or []
    if not choices:
        raise RuntimeError('empty response from server')
    return choices[0].get('message', {}).get('content', '')


def _load_worker(result_queue, backend, model_name, server_url):
    """Load the model (or check the server) and report through the queue."""
    try:
        if backend == BACKEND_SERVER:
            models = _server_ping(server_url)
            if models and model_name not in models:
                result_queue.put({'loaded': True,
                                  'warning': f'{model_name} not in {models}'})
            else:
                result_queue.put({'loaded': True})
        else:
            _load_transformers_model(model_name)
            result_queue.put({'loaded': True})
    except Exception as exc:  # reported in the GUI
        result_queue.put({'error': f'{type(exc).__name__}: {exc}'})


def _infer_worker(result_queue, backend, model_name, server_url, messages):
    """Run one inference on the local model and report through the queue."""
    try:
        if backend == BACKEND_SERVER:
            text = _server_generate(server_url, model_name, messages)
        else:
            text = _transformers_generate(_load_transformers_model(model_name),
                                          messages)
        result_queue.put({'text': text})
    except Exception as exc:  # reported in the GUI
        result_queue.put({'error': f'{type(exc).__name__}: {exc}'})


# ----------------------------------------------------------------------
# Prompt / response helpers (pure functions, unit-tested)
# ----------------------------------------------------------------------

def describe_actions(tools):
    """Describe the wired action nodes so the LLM can address them.

    Each entry carries the ``key`` the LLM must use in ``actions``: the node
    ``role`` when it declares one, otherwise its ``tool_name``.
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


def build_messages(policy, data, tools):
    persona = _PERSONAS.get(policy, _PERSONAS[POLICY_LAYA])
    actions = describe_actions(tools)
    keys = [a['key'] for a in actions]
    schema = json.loads(json.dumps(_RESPONSE_SCHEMA))
    schema['agent']['policy'] = policy
    if keys:
        template = schema['actions'].pop('<action_key>')
        for key in keys:
            schema['actions'][key] = template
    instruction = (
        'Infer what each variable measures from its name and value. '
        'Decide whether anyone must be notified. '
    )
    if keys:
        instruction += (
            'Use ONLY these action keys: ' + ', '.join(keys) + '. '
            'Address an action only if its role (or tool) is the right '
            'recipient for what you detected; leave the others out. '
        )
    else:
        instruction += (
            'No action node is wired: key actions by the recipient role you '
            'would notify (pompiers, police, samu, mairie, gestionnaire, '
            'prefecture). '
        )
    instruction += (
        'If nothing deserves a notification, return "actions": {} and '
        '"notify": false. For a Text2Speech action also add a "text" field. '
        'Return a single JSON object matching response_schema exactly.'
    )
    user_content = {
        'sensor_data': data,
        'available_actions': actions,
        'response_schema': schema,
        'instruction': instruction,
    }
    return [
        {'role': 'system', 'content': persona},
        {'role': 'user', 'content': json.dumps(user_content, ensure_ascii=False)},
    ]


def _extract_json(text):
    """Return the first JSON object found in ``text`` (fences tolerated)."""
    if not isinstance(text, str):
        return None
    cleaned = re.sub(r'```(?:json)?', '', text).strip()
    try:
        return json.loads(cleaned)
    except ValueError:
        pass
    start = cleaned.find('{')
    end = cleaned.rfind('}')
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(cleaned[start:end + 1])
    except ValueError:
        return None


def parse_response(text):
    """Parse the LLM output and normalise it into the Super JSON layout."""
    parsed = _extract_json(text)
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
    description = parsed.get('description')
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


# ----------------------------------------------------------------------
# Node
# ----------------------------------------------------------------------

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
    _ver = '0.1.0'
    node_label = _AGENT_TYPE
    node_tag = _AGENT_TYPE

    TYPE_JSON = 'JSON'
    _MAX_INPUTS = 8

    def __init__(self):
        self.tag_node_name = None
        self._node_id = None
        self._parent = None
        self._opencv_setting_dict = {}
        self.num_inputs = 1

        self._policy_name = POLICY_LAYA
        self._loaded = False
        self._loading = False
        self._state = 'READY'  # READY | RUNNING | COOLDOWN
        self._queue = queue.Queue()
        self._thread = None
        self._cooldown_start = 0.0
        self._cooldown_s = DEFAULT_COOLDOWN_S
        self._last_output = {}
        self._last_tools = []
        self._last_json_input_text = None
        self._last_tools_text = None
        self._show_json_input = True
        self._show_summary = True

        self._tag_policy = None
        self._tag_load_btn = None
        self._tag_backend = None
        self._tag_model = None
        self._tag_server = None
        self._tag_cooldown = None
        self._tag_json_input = None
        self._tag_summary = None
        self._tag_tools = None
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
        self._node_id = node_id

        self._tag_policy = tag + ':PolicyValue'
        self._tag_load_btn = tag + ':LoadPolicyBtn'
        self._tag_backend = tag + ':BackendValue'
        self._tag_model = tag + ':ModelValue'
        self._tag_server = tag + ':ServerValue'
        self._tag_cooldown = tag + ':CooldownValue'
        self._tag_json_input = tag + ':JsonInputValue'
        self._tag_summary = tag + ':SummaryValue'
        self._tag_tools = tag + ':ToolsValue'
        self._tag_status = tag + ':StatusValue'
        tag_out = tag + ':' + self.TYPE_JSON + ':Output01'
        self._tag_out_val = tag_out + 'Value'

        with dpg.node(tag=tag, parent=parent, label=self.node_label, pos=pos):

            # ── Policy + Load ────────────────────────────────────────────
            with dpg.node_attribute(tag=tag + ':PolicyAttr',
                                    attribute_type=dpg.mvNode_Attr_Static):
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

            # ── Local model ──────────────────────────────────────────────
            with dpg.node_attribute(tag=tag + ':BackendAttr',
                                    attribute_type=dpg.mvNode_Attr_Static):
                dpg.add_combo(
                    tag=self._tag_backend,
                    label='Backend',
                    items=BACKENDS,
                    default_value=BACKEND_LOCAL,
                    width=w - 70,
                    callback=self._cb_backend_changed,
                )
                dpg.add_input_text(
                    tag=self._tag_model,
                    label='Model',
                    hint='path or model name',
                    default_value=DEFAULT_MODEL,
                    width=w - 70,
                )
                dpg.add_input_text(
                    tag=self._tag_server,
                    label='Server URL',
                    default_value=DEFAULT_SERVER_URL,
                    width=w - 70,
                    show=False,
                )

            # ── Cooldown ─────────────────────────────────────────────────
            with dpg.node_attribute(tag=tag + ':CooldownAttr',
                                    attribute_type=dpg.mvNode_Attr_Static):
                dpg.add_slider_int(
                    tag=self._tag_cooldown,
                    label='Cooldown (s)',
                    default_value=self._cooldown_s,
                    min_value=1,
                    max_value=300,
                    width=w - 110,
                )

            # ── JsonInput (collapsible) ──────────────────────────────────
            with dpg.node_attribute(tag=tag + ':JsonInputAttr',
                                    attribute_type=dpg.mvNode_Attr_Static):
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

            # ── Decision (collapsible) ───────────────────────────────────
            with dpg.node_attribute(tag=tag + ':SummaryAttr',
                                    attribute_type=dpg.mvNode_Attr_Static):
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
            with dpg.node_attribute(tag=tag + ':ToolsAttr',
                                    attribute_type=dpg.mvNode_Attr_Static):
                dpg.add_text(tag=self._tag_tools,
                             default_value='Actions: (none wired)')

            # ── Add / Remove input ───────────────────────────────────────
            with dpg.node_attribute(tag=tag + ':InputMgmt',
                                    attribute_type=dpg.mvNode_Attr_Static):
                dpg.add_button(label='+ Add Input', width=w,
                               callback=self._cb_add_input)
                dpg.add_button(label='- Remove Input', width=w,
                               callback=self._cb_remove_input)

            # ── Status / output ──────────────────────────────────────────
            with dpg.node_attribute(tag=tag + ':StatusAttr',
                                    attribute_type=dpg.mvNode_Attr_Static):
                dpg.add_text(tag=self._tag_status,
                             default_value='[*] Press Load to load laya')

            with dpg.node_attribute(tag=tag_out,
                                    attribute_type=dpg.mvNode_Attr_Output):
                dpg.add_text(tag=self._tag_out_val, default_value='JSON Output')

            for i in range(self.num_inputs):
                self._create_input_slot(i)

        return self

    def _create_input_slot(self, idx):
        tag = self.tag_node_name
        slot_tag = tag + ':' + self.TYPE_JSON + f':Input{idx:02d}'
        try:
            if dpg.does_item_exist(slot_tag):
                return
            with dpg.node_attribute(tag=slot_tag, parent=tag,
                                    attribute_type=dpg.mvNode_Attr_Input):
                dpg.add_text(tag=slot_tag + 'Value',
                             default_value=f'Input {idx + 1}')
        except (SystemError, AttributeError):
            pass

    def _cb_add_input(self, sender=None, app_data=None, user_data=None):
        if self.num_inputs >= self._MAX_INPUTS:
            return
        self._create_input_slot(self.num_inputs)
        self.num_inputs += 1

    def _cb_remove_input(self, sender=None, app_data=None, user_data=None):
        if self.num_inputs <= 1:
            return
        self.num_inputs -= 1
        slot_tag = (self.tag_node_name + ':' + self.TYPE_JSON
                    + f':Input{self.num_inputs:02d}')
        try:
            if dpg.does_item_exist(slot_tag):
                dpg.delete_item(slot_tag)
        except (SystemError, AttributeError):
            pass

    # ------------------------------------------------------------------
    # Widget helpers
    # ------------------------------------------------------------------

    def _widget(self, item_tag, fallback):
        try:
            value = dpg_get_value(item_tag)
        except (SystemError, AttributeError):
            return fallback
        if isinstance(fallback, str):
            return value if isinstance(value, str) else fallback
        return value if value is not None else fallback

    def _set_status(self, text):
        try:
            dpg_set_value(self._tag_status, text)
        except (SystemError, AttributeError):
            pass

    @staticmethod
    def _set_show(item_tag, show):
        try:
            if item_tag and dpg.does_item_exist(item_tag):
                dpg.configure_item(item_tag, show=show)
        except (SystemError, AttributeError):
            pass

    def _cb_toggle_json_input(self, sender=None, app_data=None, user_data=None):
        self._show_json_input = not self._show_json_input
        self._set_show(self._tag_json_input, self._show_json_input)

    def _cb_toggle_summary(self, sender=None, app_data=None, user_data=None):
        self._show_summary = not self._show_summary
        self._set_show(self._tag_summary, self._show_summary)

    def _cb_backend_changed(self, sender=None, app_data=None, user_data=None):
        self._set_show(self._tag_server, app_data == BACKEND_SERVER)
        if self._loaded:
            self._unload()

    # ------------------------------------------------------------------
    # Policy / Load button
    # ------------------------------------------------------------------

    def _current_policy_name(self):
        name = self._widget(self._tag_policy, POLICY_LAYA)
        return name if name in _PERSONAS else POLICY_LAYA

    def _backend(self):
        backend = self._widget(self._tag_backend, BACKEND_LOCAL)
        return backend if backend in BACKENDS else BACKEND_LOCAL

    def _model_name(self):
        return self._widget(self._tag_model, DEFAULT_MODEL).strip() or DEFAULT_MODEL

    def _server_url(self):
        return self._widget(self._tag_server, DEFAULT_SERVER_URL).strip() or DEFAULT_SERVER_URL

    def _load_label(self):
        name = self._current_policy_name()
        if self._loading:
            return f'Loading {name}...'
        return f'Unload {name}' if self._loaded else f'Load {name}'

    def _refresh_load_button(self):
        try:
            if self._tag_load_btn and dpg.does_item_exist(self._tag_load_btn):
                dpg.configure_item(self._tag_load_btn, label=self._load_label())
        except (SystemError, AttributeError):
            pass

    def _cb_policy_changed(self, sender=None, app_data=None, user_data=None):
        # Selecting a persona does not activate it: the user must press Load.
        if app_data != self._policy_name and (self._loaded or self._loading):
            self._unload()
        self._policy_name = app_data if app_data in _PERSONAS else POLICY_LAYA
        self._refresh_load_button()
        self._set_status(f'[*] Press Load to load {self._policy_name}')

    def _cb_load_policy(self, sender=None, app_data=None, user_data=None):
        """Load = load the local model in a thread; Unload = stop the agent."""
        if self._loading:
            return
        self._policy_name = self._current_policy_name()
        if self._loaded:
            self._unload()
            return
        self._loading = True
        self._drain_queue()
        self._thread = threading.Thread(
            target=_load_worker,
            args=(self._queue, self._backend(), self._model_name(),
                  self._server_url()),
            daemon=True,
        )
        self._thread.start()
        self._refresh_load_button()
        self._set_status(f'[>] Loading {self._policy_name} ({self._model_name()})...')

    def _unload(self):
        self._loaded = False
        self._loading = False
        self._state = 'READY'
        self._last_output = {}
        self._drain_queue()
        self._refresh_load_button()
        self._set_status(f'[*] Press Load to load {self._policy_name}')

    def _drain_queue(self):
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    # ------------------------------------------------------------------
    # Action discovery
    # ------------------------------------------------------------------

    def _discover_tools(self, node_result_dict):
        """Collect ``get_tool_template()`` from nodes wired to our output."""
        instances = getattr(node_result_dict, '_node_instances', None)
        links = getattr(node_result_dict, '_node_link_list', None)
        if not instances or not links:
            return []
        out_prefix = self.tag_node_name + ':' + self.TYPE_JSON + ':Output'
        tools = []
        for link in links:
            if len(link) < 2 or not str(link[0]).startswith(out_prefix):
                continue
            dst_key = ':'.join(str(link[1]).split(':')[:2])
            node = instances.get(dst_key)
            template = getattr(node, 'get_tool_template', None)
            if callable(template):
                try:
                    tool = template()
                except Exception:
                    continue
                if isinstance(tool, dict):
                    tools.append(tool)
        return tools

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

        if self._loading:
            self._poll_loading()
        if not self._loaded:
            return self._result()

        if self._state == 'RUNNING':
            self._poll_inference()
        if self._state == 'COOLDOWN':
            cooldown = self._read_cooldown()
            remaining = cooldown - (time.time() - self._cooldown_start)
            if remaining <= 0:
                self._state = 'READY'
            else:
                self._refresh_action_status(int(remaining))
        if self._state == 'READY' and aggregated and any(
                v != {} for v in aggregated.values()):
            self._start_inference(aggregated)
        return self._result()

    def _result(self):
        return {'image': None, 'json': self._last_output, 'audio': None}

    def _read_cooldown(self):
        try:
            self._cooldown_s = max(1, int(dpg_get_value(self._tag_cooldown)))
        except (SystemError, AttributeError, TypeError, ValueError):
            pass
        return self._cooldown_s

    def _poll_loading(self):
        try:
            result = self._queue.get_nowait()
        except queue.Empty:
            return
        self._loading = False
        if 'error' in result:
            self._loaded = False
            self._set_status(f"[!] Load failed: {result['error']}")
        else:
            self._loaded = True
            self._state = 'READY'
            warning = result.get('warning')
            self._set_status(f'[*] {self._policy_name} loaded — READY'
                             + (f' ({warning})' if warning else ''))
        self._refresh_load_button()

    def _start_inference(self, aggregated):
        messages = build_messages(self._policy_name, aggregated, self._last_tools)
        self._drain_queue()
        self._state = 'RUNNING'
        self._thread = threading.Thread(
            target=_infer_worker,
            args=(self._queue, self._backend(), self._model_name(),
                  self._server_url(), messages),
            daemon=True,
        )
        self._thread.start()
        self._set_status(f'[>] {self._policy_name} thinking...')

    def _poll_inference(self):
        try:
            result = self._queue.get_nowait()
        except queue.Empty:
            return
        if 'error' in result:
            self._set_status(f"[!] ERROR: {result['error']}")
            self._state = 'COOLDOWN'
            self._cooldown_start = time.time()
            return
        parsed = parse_response(result.get('text', ''))
        if parsed is None:
            preview = str(result.get('text', ''))[:200]
            self._set_summary(f'[!] JSON parse error\n{preview}')
            self._set_status('[!] JSON parse error — retrying')
            self._state = 'READY'
            return
        parsed['agent']['policy'] = self._policy_name
        self._last_output = parsed
        self._set_summary(json.dumps(parsed['decision'], indent=2,
                                     ensure_ascii=False))
        self._state = 'COOLDOWN'
        self._cooldown_start = time.time()
        self._refresh_action_status(self._read_cooldown())

    def _refresh_action_status(self, remaining_s):
        actions = self._last_output.get('actions', {}) if self._last_output else {}
        if actions:
            key, action = next(iter(actions.items()))
            text = f"[!] {action.get('type', 'default').upper()} -> {', '.join(actions)}"
            message = action.get('message')
            if message:
                text += f' : {message}'
        else:
            text = '[~] nothing to notify'
        self._set_status(f'{text} ({remaining_s} s)')

    def _set_summary(self, text):
        try:
            dpg_set_value(self._tag_summary, text)
        except (SystemError, AttributeError):
            pass

    def _refresh_tools_text(self, tools):
        names = []
        for action in describe_actions(tools):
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
    # Lifecycle / persistence
    # ------------------------------------------------------------------

    def close(self, node_id):
        self._unload()

    def get_setting_dict(self, node_id):
        tag = self.tag_node_name
        try:
            pos = dpg.get_item_pos(tag)
        except (SystemError, AttributeError):
            pos = [0, 0]
        d = {
            'ver': self._ver,
            'pos': pos,
            'num_inputs': self.num_inputs,
            'policy': self._policy_name,
            'policy_loaded': self._loaded or self._loading,
            'show_json_input': self._show_json_input,
            'show_summary': self._show_summary,
        }
        for k in (self._tag_policy, self._tag_backend, self._tag_model,
                  self._tag_server, self._tag_cooldown):
            try:
                d[k] = dpg_get_value(k)
            except (SystemError, AttributeError):
                pass
        return d

    def set_setting_dict(self, node_id, setting_dict):
        wanted = int(setting_dict.get('num_inputs', 1))
        wanted = min(max(wanted, 1), self._MAX_INPUTS)
        while self.num_inputs < wanted:
            self._cb_add_input()
        for k in (self._tag_policy, self._tag_backend, self._tag_model,
                  self._tag_server, self._tag_cooldown):
            if k in setting_dict:
                try:
                    dpg_set_value(k, setting_dict[k])
                except (SystemError, AttributeError):
                    pass
        self._policy_name = setting_dict.get('policy', POLICY_LAYA)
        if self._policy_name not in _PERSONAS:
            self._policy_name = POLICY_LAYA
        self._show_json_input = bool(setting_dict.get('show_json_input', True))
        self._show_summary = bool(setting_dict.get('show_summary', True))
        self._set_show(self._tag_json_input, self._show_json_input)
        self._set_show(self._tag_summary, self._show_summary)
        self._set_show(self._tag_server, self._backend() == BACKEND_SERVER)
        if setting_dict.get('policy_loaded'):
            self._cb_load_policy()
        self._refresh_load_button()
