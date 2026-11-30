#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""SystemOneAgent — decision agent backed by the local **laya** model.

laya (Convai Innovations, Apache 2.0, ``pip install laya``) is *not* an LLM:
it is a non-autoregressive "System One" model — an encoder (ModernBERT-large
or mmBERT) with a decision head. It generates no text; it answers **typed
questions** about a *state* in a single forward pass and returns calibrated
probabilities.

The node therefore never writes rules nor prompts for text generation:

    State      = raw JSON of the wired Input nodes, enriched per variable with
                 the previous value and the change (an encoder reads a lone
                 number poorly) and a short textual summary.
    Questions  = built dynamically from the wired Action nodes:
                 - one ``noul`` question per Ntfy role ("notify <role>?"),
                 - one ``choice`` question for the ntfy priority
                   (low / default / high / urgent),
                 - one ``score`` question for the overall severity.
    Decision   = a role is notified only when P(true) >= Threshold; the
                 priority is the argmax of the choice question. Nothing above
                 the threshold -> empty ``actions`` and ``BOOL`` false.

Output Super JSON (consumed unchanged by the Ntfy node)::

    {"agent": {"type": "SystemOneAgent", "policy": "laya",
               "checkpoint": "laya"},
     "decision": {"notify": true, "priority": "high", "threshold": 0.5,
                  "roles": {"pompiers": 0.81, "mairie": 0.12},
                  "priority_probabilities": {...}, "severity": 2.1,
                  "severity_probabilities": {...}, "confidence": {...}},
     "actions": {"pompiers": {"enabled": true, "type": "high",
                              "title": "...", "message": "..."}},
     "BOOL": true}

Checkpoints (combobox): ``laya`` (English, ModernBERT-large),
``laya-typed-decisions`` (same repo, ``typed-decisions`` subfolder),
``laya-multilingual`` (mmBERT, 100+ languages). The names are aliases known to
``laya.load``; naming a checkpoint selects the classic encoder (not "vega").
"""

import hashlib
import json
import os
import queue
import threading
import time

import dearpygui.dearpygui as dpg

from node_editor.util import dpg_get_value, dpg_set_value
from node.basenode import Node as BaseNode

_AGENT_TYPE = 'SystemOneAgent'

POLICY_LAYA = 'laya'
POLICIES = [POLICY_LAYA]

CHECKPOINT_EN = 'laya'
CHECKPOINT_TYPED = 'laya-typed-decisions'
CHECKPOINT_ML = 'laya-multilingual'
CHECKPOINTS = [CHECKPOINT_EN, CHECKPOINT_TYPED, CHECKPOINT_ML]

NOTIFICATION_TYPES = ['low', 'default', 'high', 'urgent']
PRIORITY_CRITERIA = {
    'low': 'routine information, nobody needs to react now',
    'default': 'worth a look within the hour',
    'high': 'someone should react within minutes',
    'urgent': 'immediate danger, react right now',
}
SEVERITY_LEVELS = [
    'normal: the readings are ordinary for this kind of measurement',
    'noteworthy: unusual but harmless',
    'concerning: degraded or risky situation',
    'critical: dangerous situation requiring an emergency response',
]
QID_PRIORITY = 'priority'
QID_SEVERITY = 'severity'
QID_ROLE_PREFIX = 'notify_'

DEFAULT_THRESHOLD = 0.5
DEFAULT_COOLDOWN_S = 5
INSTALL_HINT = 'laya not installed — pip install laya'

# Loaded models, keyed by checkpoint name, so Reload / a second agent reuse
# the same weights instead of reloading them.
_MODEL_CACHE = {}
_MODEL_CACHE_LOCK = threading.Lock()


# ----------------------------------------------------------------------
# laya SDK access (worker threads)
# ----------------------------------------------------------------------

def _import_laya():
    """Import laya lazily; ``USE_TF=0`` avoids the TensorFlow import crash."""
    os.environ.setdefault('USE_TF', '0')
    try:
        import laya
    except ModuleNotFoundError as exc:
        raise RuntimeError(INSTALL_HINT) from exc
    return laya


def load_model(checkpoint):
    """``laya.load(checkpoint)`` with a module-level cache."""
    if checkpoint not in CHECKPOINTS:
        raise ValueError(f'unknown checkpoint {checkpoint!r}')
    with _MODEL_CACHE_LOCK:
        model = _MODEL_CACHE.get(checkpoint)
    if model is not None:
        return model
    laya = _import_laya()
    model = laya.load(checkpoint)
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE[checkpoint] = model
    return model


def _load_worker(result_queue, checkpoint):
    try:
        model = load_model(checkpoint)
        result_queue.put({'model': model})
    except Exception as exc:  # reported in the GUI status
        result_queue.put({'error': _error_text(exc)})


def _infer_worker(result_queue, model, state, questions):
    try:
        started = time.time()
        result = model.predict(state, questions)
        result_queue.put({'result': result,
                          'latency_ms': int((time.time() - started) * 1000)})
    except Exception as exc:  # reported in the GUI status
        result_queue.put({'error': _error_text(exc)})


def _error_text(exc):
    text = str(exc) or type(exc).__name__
    return text if isinstance(exc, RuntimeError) else f'{type(exc).__name__}: {text}'


# ----------------------------------------------------------------------
# State / questions / decision (pure functions, unit-tested)
# ----------------------------------------------------------------------

def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def extract_values(aggregated):
    """Numeric variables of the wired inputs: ``{name: value}``.

    Non-numeric fields and timestamps are not readings and are dropped.
    """
    values = {}
    for input_key in sorted(aggregated):
        payload = aggregated[input_key]
        if not isinstance(payload, dict):
            continue
        # A payload naming its own variable (Demo node: {"variable": "t",
        # "t": 12, "value": 12, "base": 12}) carries one reading, not three.
        named = payload.get('variable')
        if isinstance(named, str) and _is_number(payload.get(named)):
            values[named] = float(payload[named])
            continue
        for name, value in payload.items():
            if name == 'timestamp' or not _is_number(value):
                continue
            values[str(name)] = float(value)
    return values


def build_state(aggregated, previous_values):
    """State handed to laya, plus the list of validation problems.

    Every numeric variable gets its previous value and change so the encoder
    sees a trend rather than a lone number; a one-line summary repeats the
    same facts as text.
    """
    problems = []
    values = extract_values(aggregated)
    for input_key, payload in sorted(aggregated.items()):
        if not isinstance(payload, dict):
            problems.append(f'{input_key}: not a JSON object')
        elif not extract_values({input_key: payload}):
            problems.append(f'{input_key}: no numeric variable')
    readings = {}
    summary = []
    for name, value in values.items():
        previous = previous_values.get(name)
        entry = {'value': value}
        if previous is None:
            line = f'{name} = {value:g}'
        else:
            change = value - previous
            entry['previous'] = previous
            entry['change'] = round(change, 6)
            entry['trend'] = ('rising' if change > 0 else
                              'falling' if change < 0 else 'stable')
            line = f'{name} = {value:g} (previous {previous:g}, change {change:+g})'
        readings[name] = entry
        summary.append(line)
    state = {
        'summary': '; '.join(summary) if summary else 'no numeric reading',
        'readings': readings,
        'inputs': aggregated,
    }
    return state, values, problems


def describe_actions(tools):
    """Wired action nodes with the ``key`` used in ``actions`` (role or tool)."""
    described = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get('tool_name') or 'action')
        role = str(tool.get('role') or '').strip().lower()
        described.append({
            'key': role or name,
            'tool': name,
            'role': role or None,
            'description': str(tool.get('description', '')),
        })
    return described


def build_questions(tools):
    """Typed laya questions for the wired actions; ``(questions, role_keys)``."""
    questions = {}
    role_keys = []
    for action in describe_actions(tools):
        key = action['key']
        if key in role_keys:
            continue
        role_keys.append(key)
        recipient = key.replace('_', ' ')
        questions[QID_ROLE_PREFIX + key] = {
            'type': 'noul',
            'instructions': (
                f'Given these sensor readings, should "{recipient}" be '
                f'notified right now?'
            ),
            'criteria': {
                'false': f'No. Nothing in these readings concerns {recipient}.',
                'true': f'Yes. These readings call for notifying {recipient}.',
            },
        }
    questions[QID_PRIORITY] = {
        'type': 'choice',
        'instructions': (
            'If someone had to be notified about these sensor readings, '
            'which notification priority fits?'
        ),
        'criteria': dict(PRIORITY_CRITERIA),
    }
    questions[QID_SEVERITY] = {
        'type': 'score',
        'instructions': 'How severe is the situation described by these sensor readings?',
        'criteria': list(SEVERITY_LEVELS),
    }
    return questions, role_keys


def values_fingerprint(values):
    """Hash of the current readings; identical readings skip the inference."""
    return hashlib.md5(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _answer(answers, qid, expected_type):
    answer = answers.get(qid)
    if not isinstance(answer, dict):
        raise ValueError(f'missing answer {qid!r}')
    if answer.get('type', expected_type) != expected_type:
        raise ValueError(f'answer {qid!r}: expected {expected_type}, got {answer.get("type")!r}')
    return answer


def build_message(values, probability, severity):
    parts = [f'{name}={value:g}' for name, value in values.items()]
    text = ', '.join(parts) if parts else 'no reading'
    text += f' | P={probability:.2f}'
    if severity is not None:
        text += f' | severity {severity:.1f}/{len(SEVERITY_LEVELS) - 1}'
    return text


def decide(result, role_keys, values, threshold, checkpoint):
    """Turn a ``predict`` result into the Super JSON. Raises ValueError if malformed."""
    if not isinstance(result, dict) or not isinstance(result.get('answers'), dict):
        raise ValueError('predict() returned no "answers" dict')
    answers = result['answers']

    priority_answer = _answer(answers, QID_PRIORITY, 'choice')
    priority = priority_answer.get('choice')
    if priority not in NOTIFICATION_TYPES:
        raise ValueError(f'priority answer {priority!r} not in {NOTIFICATION_TYPES}')
    priority_probs = priority_answer.get('probabilities', {})

    severity = None
    severity_probs = {}
    if QID_SEVERITY in answers:
        severity_answer = _answer(answers, QID_SEVERITY, 'score')
        severity = severity_answer.get('score')
        if not _is_number(severity):
            raise ValueError('severity answer has no numeric score')
        severity_probs = severity_answer.get('probabilities', {})

    roles = {}
    confidence = {}
    for key in role_keys:
        answer = _answer(answers, QID_ROLE_PREFIX + key, 'noul')
        probability = answer.get('noul')
        if not _is_number(probability):
            raise ValueError(f'role {key!r}: no P(true)')
        roles[key] = round(float(probability), 4)
        confidence[key] = answer.get('answer_confidence', answer.get('confidence'))

    actions = {}
    for key, probability in roles.items():
        if probability >= threshold:
            actions[key] = {
                'enabled': True,
                'type': priority,
                'title': f'{priority.upper()} · {key}',
                'message': build_message(values, probability, severity),
                'probability': probability,
            }
    return {
        'agent': {'type': _AGENT_TYPE, 'policy': POLICY_LAYA,
                  'checkpoint': checkpoint},
        'decision': {
            'notify': bool(actions),
            'priority': priority,
            'priority_probabilities': priority_probs,
            'severity': severity,
            'severity_probabilities': severity_probs,
            'threshold': threshold,
            'roles': roles,
            'confidence': confidence,
        },
        'actions': actions,
        'BOOL': bool(actions),
    }


def format_decision(output):
    decision = output.get('decision', {})
    lines = []
    for key, probability in decision.get('roles', {}).items():
        mark = '>>' if key in output.get('actions', {}) else '  '
        lines.append(f'{mark} {key}: P={probability:.2f}')
    lines.append(f'priority: {decision.get("priority")} '
                 + json.dumps(decision.get('priority_probabilities', {})))
    if decision.get('severity') is not None:
        lines.append(f'severity: {decision["severity"]:.2f}')
    lines.append(f'threshold: {decision.get("threshold")} -> '
                 + ('NOTIFY ' + ', '.join(output.get('actions', {}))
                    if output.get('BOOL') else 'nothing to send'))
    return '\n'.join(lines)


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
    _ver = '0.2.0'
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
        self._checkpoint = CHECKPOINT_EN
        self._model = None
        self._loading = False
        self._state = 'READY'  # READY | RUNNING | COOLDOWN
        self._queue = queue.Queue()
        self._thread = None
        self._cooldown_start = 0.0
        self._cooldown_s = DEFAULT_COOLDOWN_S
        self._threshold = DEFAULT_THRESHOLD
        self._last_output = {}
        self._last_tools = []
        self._last_fingerprint = None
        self._previous_values = {}
        self._pending = None  # (role_keys, values, checkpoint) of the running call
        self._last_json_input_text = None
        self._last_tools_text = None
        self._show_json_input = True
        self._show_summary = True

        self._tag_policy = None
        self._tag_load_btn = None
        self._tag_checkpoint = None
        self._tag_threshold = None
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
        self._tag_checkpoint = tag + ':CheckpointValue'
        self._tag_threshold = tag + ':ThresholdValue'
        self._tag_cooldown = tag + ':CooldownValue'
        self._tag_json_input = tag + ':JsonInputValue'
        self._tag_summary = tag + ':SummaryValue'
        self._tag_tools = tag + ':ToolsValue'
        self._tag_status = tag + ':StatusValue'
        tag_out = tag + ':' + self.TYPE_JSON + ':Output01'
        self._tag_out_val = tag_out + 'Value'

        with dpg.node(tag=tag, parent=parent, label=self.node_label, pos=pos):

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
                dpg.add_combo(
                    tag=self._tag_checkpoint,
                    label='Checkpoint',
                    items=CHECKPOINTS,
                    default_value=CHECKPOINT_EN,
                    width=w - 70,
                    callback=self._cb_checkpoint_changed,
                )
                dpg.add_button(
                    tag=self._tag_load_btn,
                    label=self._load_label(),
                    width=w,
                    callback=self._cb_load_policy,
                )

            with dpg.node_attribute(tag=tag + ':ThresholdAttr',
                                    attribute_type=dpg.mvNode_Attr_Static):
                dpg.add_slider_float(
                    tag=self._tag_threshold,
                    label='Threshold',
                    default_value=self._threshold,
                    min_value=0.0,
                    max_value=1.0,
                    format='%.2f',
                    width=w - 110,
                )
                dpg.add_slider_int(
                    tag=self._tag_cooldown,
                    label='Cooldown (s)',
                    default_value=self._cooldown_s,
                    min_value=1,
                    max_value=300,
                    width=w - 110,
                )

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

            with dpg.node_attribute(tag=tag + ':ToolsAttr',
                                    attribute_type=dpg.mvNode_Attr_Static):
                dpg.add_text(tag=self._tag_tools,
                             default_value='Actions: (none wired)')

            with dpg.node_attribute(tag=tag + ':InputMgmt',
                                    attribute_type=dpg.mvNode_Attr_Static):
                dpg.add_button(label='+ Add Input', width=w,
                               callback=self._cb_add_input)
                dpg.add_button(label='- Remove Input', width=w,
                               callback=self._cb_remove_input)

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
        if isinstance(fallback, (int, float)):
            return value if _is_number(value) else fallback
        return value if value is not None else fallback

    def _set_status(self, text):
        try:
            dpg_set_value(self._tag_status, text)
        except (SystemError, AttributeError):
            pass

    def _set_summary(self, text):
        try:
            dpg_set_value(self._tag_summary, text)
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

    # ------------------------------------------------------------------
    # Policy / checkpoint / Load button
    # ------------------------------------------------------------------

    @property
    def _loaded(self):
        return self._model is not None

    def _current_policy_name(self):
        name = self._widget(self._tag_policy, self._policy_name)
        return name if name in POLICIES else POLICY_LAYA

    def _current_checkpoint(self):
        name = self._widget(self._tag_checkpoint, self._checkpoint)
        return name if name in CHECKPOINTS else CHECKPOINT_EN

    def _read_threshold(self):
        value = self._widget(self._tag_threshold, self._threshold)
        self._threshold = min(max(float(value), 0.0), 1.0)
        return self._threshold

    def _read_cooldown(self):
        value = self._widget(self._tag_cooldown, self._cooldown_s)
        self._cooldown_s = max(1, int(value))
        return self._cooldown_s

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
        if app_data != self._policy_name and (self._loaded or self._loading):
            self._unload()
        self._policy_name = app_data if app_data in POLICIES else POLICY_LAYA
        self._refresh_load_button()
        self._set_status(f'[*] Press Load to load {self._policy_name}')

    def _cb_checkpoint_changed(self, sender=None, app_data=None, user_data=None):
        if app_data != self._checkpoint and (self._loaded or self._loading):
            self._unload()
        self._checkpoint = app_data if app_data in CHECKPOINTS else CHECKPOINT_EN

    def _cb_load_policy(self, sender=None, app_data=None, user_data=None):
        """Load = laya.load(checkpoint) in a thread; Unload = stop the agent."""
        if self._loading:
            return
        self._policy_name = self._current_policy_name()
        if self._loaded:
            self._unload()
            return
        self._checkpoint = self._current_checkpoint()
        self._loading = True
        self._drain_queue()
        self._thread = threading.Thread(
            target=_load_worker, args=(self._queue, self._checkpoint), daemon=True)
        self._thread.start()
        self._refresh_load_button()
        self._set_status(f'[>] Loading {self._checkpoint}...')

    def _unload(self):
        self._model = None
        self._loading = False
        self._state = 'READY'
        self._last_output = {}
        self._last_fingerprint = None
        self._previous_values = {}
        self._pending = None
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
            template = getattr(instances.get(dst_key), 'get_tool_template', None)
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
            remaining = self._read_cooldown() - (time.time() - self._cooldown_start)
            if remaining <= 0:
                self._state = 'READY'
            else:
                self._refresh_action_status(int(remaining))
        if self._state == 'READY' and aggregated:
            self._maybe_start_inference(aggregated)
        return self._result()

    def _result(self):
        return {'image': None, 'json': self._last_output, 'audio': None}

    def _poll_loading(self):
        try:
            result = self._queue.get_nowait()
        except queue.Empty:
            return
        self._loading = False
        if 'error' in result:
            self._model = None
            self._set_status(f"[!] Load failed: {result['error']}")
        else:
            self._model = result['model']
            self._state = 'READY'
            self._last_fingerprint = None
            self._set_status(f'[*] {self._checkpoint} loaded — READY')
        self._refresh_load_button()

    def _maybe_start_inference(self, aggregated):
        state, values, problems = build_state(aggregated, self._previous_values)
        if problems:
            self._set_status('[!] Unreadable input: ' + '; '.join(problems))
        if not values:
            return
        fingerprint = values_fingerprint(values)
        if fingerprint == self._last_fingerprint:
            return
        questions, role_keys = build_questions(self._last_tools)
        if not role_keys:
            self._set_status('[*] READY — wire an action node (Ntfy) to get questions')
            return
        self._last_fingerprint = fingerprint
        self._pending = (role_keys, values, self._checkpoint)
        self._drain_queue()
        self._state = 'RUNNING'
        self._thread = threading.Thread(
            target=_infer_worker,
            args=(self._queue, self._model, state, questions),
            daemon=True,
        )
        self._thread.start()
        self._set_status(f'[>] {self._policy_name} deciding ({len(questions)} questions)...')

    def _poll_inference(self):
        try:
            result = self._queue.get_nowait()
        except queue.Empty:
            return
        role_keys, values, checkpoint = self._pending or ([], {}, self._checkpoint)
        self._pending = None
        self._previous_values = dict(values)
        self._state = 'COOLDOWN'
        self._cooldown_start = time.time()
        if 'error' in result:
            self._set_status(f"[!] predict failed: {result['error']}")
            return
        try:
            output = decide(result['result'], role_keys, values,
                            self._read_threshold(), checkpoint)
        except (ValueError, TypeError, KeyError) as exc:
            self._set_status(f'[!] malformed answer: {exc}')
            self._set_summary(str(result.get('result'))[:300])
            return
        self._last_output = output
        self._set_summary(format_decision(output))
        self._refresh_action_status(self._read_cooldown(),
                                    result.get('latency_ms'))

    def _refresh_action_status(self, remaining_s, latency_ms=None):
        actions = self._last_output.get('actions', {}) if self._last_output else {}
        if actions:
            first = next(iter(actions.values()))
            text = f"[!] {first['type'].upper()} -> {', '.join(actions)}"
        else:
            text = '[~] nothing to notify'
        if latency_ms is not None:
            text += f' · {latency_ms} ms'
        self._set_status(f'{text} ({remaining_s} s)')

    def _refresh_tools_text(self, tools):
        names = [f"{a['tool']}[{a['role']}]" if a['role'] else a['tool']
                 for a in describe_actions(tools)]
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
        try:
            pos = dpg.get_item_pos(self.tag_node_name)
        except (SystemError, AttributeError):
            pos = [0, 0]
        d = {
            'ver': self._ver,
            'pos': pos,
            'num_inputs': self.num_inputs,
            'policy': self._policy_name,
            'checkpoint': self._current_checkpoint(),
            'policy_loaded': self._loaded or self._loading,
            'show_json_input': self._show_json_input,
            'show_summary': self._show_summary,
        }
        for k in (self._tag_policy, self._tag_checkpoint, self._tag_threshold,
                  self._tag_cooldown):
            try:
                d[k] = dpg_get_value(k)
            except (SystemError, AttributeError):
                pass
        return d

    def set_setting_dict(self, node_id, setting_dict):
        wanted = min(max(int(setting_dict.get('num_inputs', 1)), 1), self._MAX_INPUTS)
        while self.num_inputs < wanted:
            self._cb_add_input()
        for k in (self._tag_policy, self._tag_checkpoint, self._tag_threshold,
                  self._tag_cooldown):
            if k in setting_dict:
                try:
                    dpg_set_value(k, setting_dict[k])
                except (SystemError, AttributeError):
                    pass
        self._policy_name = setting_dict.get('policy', POLICY_LAYA)
        if self._policy_name not in POLICIES:
            self._policy_name = POLICY_LAYA
        checkpoint = setting_dict.get('checkpoint', CHECKPOINT_EN)
        self._checkpoint = checkpoint if checkpoint in CHECKPOINTS else CHECKPOINT_EN
        self._show_json_input = bool(setting_dict.get('show_json_input', True))
        self._show_summary = bool(setting_dict.get('show_summary', True))
        self._set_show(self._tag_json_input, self._show_json_input)
        self._set_show(self._tag_summary, self._show_summary)
        if setting_dict.get('policy_loaded'):
            self._cb_load_policy()
        self._refresh_load_button()
