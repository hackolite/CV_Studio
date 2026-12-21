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
    Questions  = built dynamically from the wired Action nodes, according
                 to the Method combobox:
                 A. noul + choice — ONE global ``noul`` (act or not) and ONE
                    ``choice`` over the wired Ntfy roles (who), asked only
                    with >= 2 distinct roles; one recipient (two with the
                    "Second role threshold" slider).
                 B. noul per role — one ``noul`` per wired Ntfy; every role
                    with P(true) >= Threshold is notified (several).
                 C. choice only — one ``choice`` over the roles plus a
                    "nothing" option; act = 1 - P(nothing); one recipient.
    Decision   = act only when P >= Threshold; recipients as above, gated
                 by "Min role confidence" / "Second role threshold" (A, C).
                 Below the threshold -> empty ``actions`` and ``BOOL`` false.

The notification priority is *not* guessed: the agent emits no ``type`` so
the Ntfy node applies its own configured Type.

Output Super JSON (consumed unchanged by the Ntfy node)::

    {"agent": {"type": "SystemOneAgent", "policy": "laya",
               "checkpoint": "laya"},
     "decision": {"method": "A: noul + choice", "act": 0.85, "threshold": 0.5,
                  "roles": {"pompiers": 0.7, "police": 0.2, "mairie": 0.1},
                  "notified": ["pompiers"], "min_role_confidence": 0.0,
                  "second_role_threshold": 1.0, "confidence": {...}},
     "actions": {"pompiers": {"enabled": true, "title": "...",
                              "message": "...", "probability": 0.7}},
     "BOOL": true}

Limit: a ``choice`` (A, C) names one main recipient (probabilities sum to 1);
"pompiers AND police" needs "Second role threshold" or method B.

Checkpoints (combobox): ``laya`` (English, ModernBERT-large),
``laya-typed-decisions`` (same repo, ``typed-decisions`` subfolder),
``laya-multilingual`` (mmBERT, 100+ languages). The names are aliases known to
``laya.load``; naming a checkpoint selects the classic encoder (not "vega").
"""

import hashlib
import importlib
import json
import os
import queue
import subprocess
import sys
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

QID_ACT = 'act'
QID_ROLE = 'role'
QID_ROLE_PREFIX = 'notify_'
NONE_OPTION = 'nothing'

# Question designs selectable with the Method combobox.
METHOD_A = 'A: noul + choice'       # one global noul, one choice of role
METHOD_B = 'B: noul per role'       # one noul per wired Ntfy, several recipients
METHOD_C = 'C: choice only'         # one choice with a "nothing" option
METHODS = [METHOD_A, METHOD_B, METHOD_C]
DEFAULT_METHOD = METHOD_A

DEFAULT_THRESHOLD = 0.5
DEFAULT_MIN_ROLE_CONFIDENCE = 0.0
DEFAULT_SECOND_ROLE_THRESHOLD = 1.0  # 1.0 disables the second recipient
DEFAULT_COOLDOWN_S = 5
INSTALL_HINT = 'laya not installed — pip install laya'
FROZEN_HINT = ('laya is not bundled in this CV_Studio executable — rebuild it '
               '(pip install -r requirements.txt, then python build_exe.py) '
               'or run CV_Studio from source')


def is_frozen():
    """True inside a PyInstaller build (no pip, packages must be bundled)."""
    return bool(getattr(sys, 'frozen', False))


def install_hint(exc=None):
    """Status text for a failed ``import laya``.

    Only a missing ``laya`` itself gets the ``pip install laya`` hint, with
    the interpreter to install into (the app may run in another venv than
    the shell). A missing dependency names that module instead.
    """
    missing = getattr(exc, 'name', None)
    if is_frozen():
        detail = f' (missing module: {missing})' if missing else ''
        return FROZEN_HINT + detail
    if missing and missing.split('.')[0] != 'laya':
        return f'laya dependency missing: {missing} — pip install laya (re-run to get deps)'
    return f'{INSTALL_HINT} (python: {sys.executable})'

# Loaded models, keyed by checkpoint name, so Reload / a second agent reuse
# the same weights instead of reloading them.
_MODEL_CACHE = {}
_MODEL_CACHE_LOCK = threading.Lock()


# ----------------------------------------------------------------------
# laya SDK access (worker threads)
# ----------------------------------------------------------------------

PIP_INSTALL_TIMEOUT_S = 900


def _pip_install_laya(progress=None):
    """``python -m pip install laya`` with the interpreter running the app."""
    if progress:
        progress(f'installing laya into {sys.executable} (pip)...')
    cmd = [sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check', 'laya']
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=PIP_INSTALL_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f'pip install laya failed: {exc}') from exc
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or '').strip().splitlines()[-1:]
        detail = tail[0] if tail else f'exit code {proc.returncode}'
        raise RuntimeError(f'pip install laya failed: {detail}')
    importlib.invalidate_caches()


TORCHVISION_HINT = ('torchvision cannot be loaded (torch/torchvision version '
                    'mismatch, e.g. "operator torchvision::nms does not exist")')


def _guard_torchvision(progress=None):
    """Neutralise a broken torchvision before laya/transformers import it.

    laya only needs a text encoder; torchvision is optional for transformers.
    When torch and torchvision do not match, ``import torchvision`` raises
    ``RuntimeError: operator torchvision::nms does not exist``.  Masking the
    package makes transformers see it as unavailable instead of crashing.
    """
    if sys.modules.get('torchvision', False) is None:
        return False   # already masked
    try:
        importlib.import_module('torchvision')
        return True
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.split('.')[0] == 'torchvision':
            return False   # simply not installed: nothing to mask
        broken = exc
    except Exception as exc:  # RuntimeError, OSError, ImportError...
        broken = exc
    for name in [n for n in sys.modules
                 if n == 'torchvision' or n.startswith('torchvision.')]:
        del sys.modules[name]
    sys.modules['torchvision'] = None
    if progress:
        progress(f'{TORCHVISION_HINT}: {type(broken).__name__} — continuing without it')
    return False


def _import_laya(auto_install=False, progress=None):
    """Import laya lazily; ``USE_TF=0`` avoids the TensorFlow import crash.

    With ``auto_install`` the package (or its missing dependency) is installed
    with pip into the running interpreter, then the import is retried once.
    """
    os.environ.setdefault('USE_TF', '0')
    _guard_torchvision(progress)
    try:
        return importlib.import_module('laya')
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.split('.')[0] == 'torchvision':
            raise RuntimeError(TORCHVISION_HINT + ' — reinstall matching versions: '
                               'pip install --upgrade torch torchvision') from exc
        if not auto_install or is_frozen():
            raise RuntimeError(install_hint(exc)) from exc
    _pip_install_laya(progress)
    try:
        return importlib.import_module('laya')
    except ModuleNotFoundError as exc:
        raise RuntimeError(install_hint(exc)) from exc


def load_model(checkpoint, auto_install=False, progress=None):
    """``laya.load(checkpoint)`` with a module-level cache."""
    if checkpoint not in CHECKPOINTS:
        raise ValueError(f'unknown checkpoint {checkpoint!r}')
    with _MODEL_CACHE_LOCK:
        model = _MODEL_CACHE.get(checkpoint)
    if model is not None:
        return model
    laya = _import_laya(auto_install=auto_install, progress=progress)
    if progress:
        progress(f'loading {checkpoint}...')
    model = laya.load(checkpoint)
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE[checkpoint] = model
    return model


def _load_worker(result_queue, checkpoint, auto_install=True):
    def progress(text):
        result_queue.put({'progress': text})

    try:
        model = load_model(checkpoint, auto_install=auto_install, progress=progress)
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


def role_keys_of(tools):
    """Distinct recipient keys (Role, or tool_name when Role is empty)."""
    keys = []
    for action in describe_actions(tools):
        if action['key'] not in keys:
            keys.append(action['key'])
    return keys


def _pretty(key):
    return key.replace('_', ' ')


def _act_question():
    return {
        'type': 'noul',
        'instructions': (
            'Does this sensor data describe a situation that requires '
            'notifying someone?'
        ),
        'criteria': {
            'false': 'No. The readings are ordinary; nobody needs to be told.',
            'true': 'Yes. Someone should be notified about these readings.',
        },
    }


def _role_criteria(role_keys):
    return {
        key: f'Notify "{_pretty(key)}": the situation falls under what '
             f'{_pretty(key)} handles.'
        for key in role_keys
    }


def build_questions(tools, method=DEFAULT_METHOD):
    """Typed laya questions for the wired actions; ``(questions, role_keys)``.

    A: one global ``noul`` (act or not) and, when at least two distinct roles
       are wired, one ``choice`` whose options are those roles.
    B: one ``noul`` per role ("notify <role>?"), several recipients possible.
    C: one ``choice`` whose options are the roles plus ``nothing``.
    Nothing about priority or severity: the Ntfy node owns its priority.
    """
    role_keys = role_keys_of(tools)
    questions = {}
    if method == METHOD_B:
        for key in role_keys:
            questions[QID_ROLE_PREFIX + key] = {
                'type': 'noul',
                'instructions': (
                    f'Given this sensor data, should "{_pretty(key)}" be '
                    f'notified right now?'
                ),
                'criteria': {
                    'false': f'No. Nothing here concerns {_pretty(key)}.',
                    'true': f'Yes. {_pretty(key)} should be notified.',
                },
            }
        if not questions:
            questions[QID_ACT] = _act_question()
    elif method == METHOD_C:
        criteria = _role_criteria(role_keys)
        criteria[NONE_OPTION] = 'Notify nobody: the readings do not call for any action.'
        questions[QID_ROLE] = {
            'type': 'choice',
            'instructions': (
                'Given this sensor data, who should be notified, if anyone?'
            ),
            'criteria': criteria,
        }
    else:
        questions[QID_ACT] = _act_question()
        if len(role_keys) >= 2:
            questions[QID_ROLE] = {
                'type': 'choice',
                'instructions': (
                    'If someone must be notified about this sensor data, who is '
                    'the right recipient?'
                ),
                'criteria': _role_criteria(role_keys),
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


def build_message(values, act_probability, role_probability=None):
    parts = [f'{name}={value:g}' for name, value in values.items()]
    text = ', '.join(parts) if parts else 'no reading'
    text += f' | act P={act_probability:.2f}'
    if role_probability is not None:
        text += f' | role P={role_probability:.2f}'
    return text


def _confidence(answer):
    return answer.get('answer_confidence', answer.get('confidence'))


def _choice_probabilities(answers, labels):
    role_answer = _answer(answers, QID_ROLE, 'choice')
    probabilities = role_answer.get('probabilities')
    if not isinstance(probabilities, dict):
        raise ValueError('role answer has no probabilities')
    out = {}
    for key in labels:
        probability = probabilities.get(key)
        if not _is_number(probability):
            raise ValueError(f'role {key!r}: no probability')
        out[key] = round(float(probability), 4)
    return out, _confidence(role_answer)


def _pick_recipients(roles, min_role_confidence, second_role_threshold):
    ranked = sorted(roles.items(), key=lambda kv: kv[1], reverse=True)
    if not ranked or ranked[0][1] < min_role_confidence:
        return []
    notified = [ranked[0][0]]
    if len(ranked) > 1 and ranked[1][1] >= second_role_threshold:
        notified.append(ranked[1][0])
    return notified


def decide(result, role_keys, values, threshold, checkpoint,
           min_role_confidence=DEFAULT_MIN_ROLE_CONFIDENCE,
           second_role_threshold=DEFAULT_SECOND_ROLE_THRESHOLD,
           method=DEFAULT_METHOD):
    """Turn a ``predict`` result into the Super JSON. Raises ValueError if malformed.

    A: noul decides whether to act (P(true) >= threshold); the choice picks
       the recipient (argmax, gated by ``min_role_confidence``; the runner-up
       is added when it reaches ``second_role_threshold``).
    B: every role whose noul P(true) >= threshold is notified; ``act`` is the
       highest of those probabilities.
    C: ``act`` = 1 - P(nothing); when act >= threshold the recipient is picked
       as in A among the real roles.
    """
    if not isinstance(result, dict) or not isinstance(result.get('answers'), dict):
        raise ValueError('predict() returned no "answers" dict')
    answers = result['answers']
    confidence = {}
    roles = {}
    none_probability = None

    if method == METHOD_B and role_keys:
        for key in role_keys:
            answer = _answer(answers, QID_ROLE_PREFIX + key, 'noul')
            probability = answer.get('noul')
            if not _is_number(probability):
                raise ValueError(f'role {key!r}: no P(true)')
            roles[key] = round(float(probability), 4)
            confidence[key] = _confidence(answer)
        act = max(roles.values())
        notified = [key for key, p in roles.items() if p >= threshold]
    elif method == METHOD_C:
        probabilities, confidence[QID_ROLE] = _choice_probabilities(
            answers, list(role_keys) + [NONE_OPTION])
        none_probability = probabilities.pop(NONE_OPTION)
        roles = probabilities
        act = round(1.0 - none_probability, 4)
        notified = (_pick_recipients(roles, min_role_confidence, second_role_threshold)
                    if act >= threshold else [])
    else:
        act_answer = _answer(answers, QID_ACT, 'noul')
        act = act_answer.get('noul')
        if not _is_number(act):
            raise ValueError('act answer has no P(true)')
        act = round(float(act), 4)
        confidence[QID_ACT] = _confidence(act_answer)
        if len(role_keys) >= 2:
            roles, confidence[QID_ROLE] = _choice_probabilities(answers, role_keys)
        elif role_keys:
            roles[role_keys[0]] = 1.0
        notified = (_pick_recipients(roles, min_role_confidence, second_role_threshold)
                    if act >= threshold else [])

    actions = {}
    for key in notified:
        role_probability = roles[key] if len(roles) > 1 else None
        actions[key] = {
            'enabled': True,
            'title': key,
            'message': build_message(values, act, role_probability),
            'probability': roles[key],
        }
    decision = {
        'method': method,
        'act': act,
        'threshold': threshold,
        'roles': roles,
        'notified': notified,
        'min_role_confidence': min_role_confidence,
        'second_role_threshold': second_role_threshold,
        'confidence': confidence,
    }
    if none_probability is not None:
        decision['nothing'] = none_probability
    return {
        'agent': {'type': _AGENT_TYPE, 'policy': POLICY_LAYA,
                  'checkpoint': checkpoint},
        'decision': decision,
        'actions': actions,
        'BOOL': bool(actions),
    }


def format_decision(output):
    """``act 0.85 | pompiers 0.70, police 0.20, mairie 0.10 -> pompiers``."""
    decision = output.get('decision', {})
    ranked = sorted(decision.get('roles', {}).items(),
                    key=lambda kv: kv[1], reverse=True)
    text = f'act {decision.get("act", 0.0):.2f}'
    if ranked:
        text += ' | ' + ', '.join(f'{key} {p:.2f}' for key, p in ranked)
    if decision.get('nothing') is not None:
        text += f', {NONE_OPTION} {decision["nothing"]:.2f}'
    notified = decision.get('notified') or []
    text += ' -> ' + (', '.join(notified) if notified else 'nothing')
    return text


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
    _ver = '0.3.0'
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
        self._method = DEFAULT_METHOD
        self._model = None
        self._loading = False
        self._state = 'READY'  # READY | RUNNING | COOLDOWN
        self._queue = queue.Queue()
        self._thread = None
        self._cooldown_start = 0.0
        self._cooldown_s = DEFAULT_COOLDOWN_S
        self._threshold = DEFAULT_THRESHOLD
        self._min_role_confidence = DEFAULT_MIN_ROLE_CONFIDENCE
        self._second_role_threshold = DEFAULT_SECOND_ROLE_THRESHOLD
        self._last_output = {}
        self._last_tools = []
        self._last_fingerprint = None
        self._previous_values = {}
        self._pending = None  # (role_keys, values, checkpoint, method) of the running call
        self._last_json_input_text = None
        self._show_json_input = True
        self._show_summary = True

        self._tag_policy = None
        self._tag_load_btn = None
        self._tag_checkpoint = None
        self._tag_method = None
        self._tag_threshold = None
        self._tag_min_role = None
        self._tag_second_role = None
        self._tag_cooldown = None
        self._tag_json_input = None
        self._tag_summary = None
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
        self._tag_method = tag + ':MethodValue'
        self._tag_threshold = tag + ':ThresholdValue'
        self._tag_min_role = tag + ':MinRoleConfidenceValue'
        self._tag_second_role = tag + ':SecondRoleThresholdValue'
        self._tag_cooldown = tag + ':CooldownValue'
        self._tag_json_input = tag + ':JsonInputValue'
        self._tag_summary = tag + ':SummaryValue'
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
                dpg.add_combo(
                    tag=self._tag_method,
                    label='Method',
                    items=METHODS,
                    default_value=DEFAULT_METHOD,
                    width=w - 70,
                    callback=self._cb_method_changed,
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
                dpg.add_slider_float(
                    tag=self._tag_min_role,
                    label='Min role confidence',
                    default_value=self._min_role_confidence,
                    min_value=0.0,
                    max_value=1.0,
                    format='%.2f',
                    width=w - 110,
                )
                dpg.add_slider_float(
                    tag=self._tag_second_role,
                    label='Second role threshold',
                    default_value=self._second_role_threshold,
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

    def _current_method(self):
        name = self._widget(self._tag_method, self._method)
        self._method = name if name in METHODS else DEFAULT_METHOD
        return self._method

    def _cb_method_changed(self, sender=None, app_data=None, user_data=None):
        self._method = app_data if app_data in METHODS else DEFAULT_METHOD
        self._last_fingerprint = None  # re-ask with the new questions

    def _read_threshold(self):
        value = self._widget(self._tag_threshold, self._threshold)
        self._threshold = min(max(float(value), 0.0), 1.0)
        return self._threshold

    def _read_unit(self, item_tag, current):
        value = self._widget(item_tag, current)
        return min(max(float(value), 0.0), 1.0)

    def _read_min_role_confidence(self):
        self._min_role_confidence = self._read_unit(self._tag_min_role,
                                                    self._min_role_confidence)
        return self._min_role_confidence

    def _read_second_role_threshold(self):
        self._second_role_threshold = self._read_unit(self._tag_second_role,
                                                      self._second_role_threshold)
        return self._second_role_threshold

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
        if 'progress' in result:
            self._set_status(f"[>] {result['progress']}")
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
        method = self._current_method()
        questions, role_keys = build_questions(self._last_tools, method)
        if not role_keys:
            self._set_status('[*] no action node connected')
            return
        self._last_fingerprint = fingerprint
        self._pending = (role_keys, values, self._checkpoint, method)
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
        role_keys, values, checkpoint, method = (
            self._pending or ([], {}, self._checkpoint, self._method))
        self._pending = None
        self._previous_values = dict(values)
        self._state = 'COOLDOWN'
        self._cooldown_start = time.time()
        if 'error' in result:
            self._set_status(f"[!] predict failed: {result['error']}")
            return
        try:
            output = decide(result['result'], role_keys, values,
                            self._read_threshold(), checkpoint,
                            self._read_min_role_confidence(),
                            self._read_second_role_threshold(), method)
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
            text = f"[!] notify {', '.join(actions)}"
        else:
            text = '[~] nothing to notify'
        if latency_ms is not None:
            text += f' · {latency_ms} ms'
        self._set_status(f'{text} ({remaining_s} s)')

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
            'method': self._current_method(),
            'policy_loaded': self._loaded or self._loading,
            'show_json_input': self._show_json_input,
            'show_summary': self._show_summary,
        }
        for k in (self._tag_policy, self._tag_checkpoint, self._tag_method,
                  self._tag_threshold, self._tag_min_role, self._tag_second_role,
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
        for k in (self._tag_policy, self._tag_checkpoint, self._tag_method,
                  self._tag_threshold, self._tag_min_role, self._tag_second_role,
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
        method = setting_dict.get('method', DEFAULT_METHOD)
        self._method = method if method in METHODS else DEFAULT_METHOD
        self._show_json_input = bool(setting_dict.get('show_json_input', True))
        self._show_summary = bool(setting_dict.get('show_summary', True))
        self._set_show(self._tag_json_input, self._show_json_input)
        self._set_show(self._tag_summary, self._show_summary)
        if setting_dict.get('policy_loaded'):
            self._cb_load_policy()
        self._refresh_load_button()
