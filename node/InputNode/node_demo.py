#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Demo input node — periodically emits a synthetic JSON variable.

The node simulates a sensor so that agents and actions can be tested without
real hardware. The user configures:

    Period (s)       slider  -> how often a new JSON is emitted
    Randomness       slider  -> amplitude of the random noise added to the value
    Variable name    field   -> JSON key (e.g. ``temp1_celsius``)
    Value            -/+     -> base value (e.g. ``12`` for 12 °C)

Example output, emitted once per second with ``Value = 12``::

    {"temp1_celsius": 12.73, "variable": "temp1_celsius", "value": 12.73,
     "base": 12, "timestamp": 1700000000.0}
"""

import random
import time

import dearpygui.dearpygui as dpg

from node_editor.util import dpg_get_value, dpg_set_value
from node.basenode import Node as BaseNode

DEFAULT_PERIOD_S = 1.0
DEFAULT_RANDOMNESS = 2.0
DEFAULT_VARIABLE_NAME = 'temp1_celsius'
DEFAULT_VALUE = 12

MIN_PERIOD_S = 0.1
MAX_PERIOD_S = 60.0
MAX_RANDOMNESS = 20.0


def generate_sample(variable_name, base_value, randomness, rng=random,
                    timestamp=None):
    """Build one JSON sample: ``base_value`` plus uniform noise in ``±randomness``.

    The value is exposed both under ``variable_name`` (so downstream nodes can
    address it directly) and under the generic ``value`` key.
    """
    name = (variable_name or '').strip() or DEFAULT_VARIABLE_NAME
    try:
        base = float(base_value)
    except (TypeError, ValueError):
        base = float(DEFAULT_VALUE)
    try:
        amplitude = max(0.0, float(randomness))
    except (TypeError, ValueError):
        amplitude = 0.0

    noise = rng.uniform(-amplitude, amplitude) if amplitude > 0 else 0.0
    value = round(base + noise, 2)
    if timestamp is None:
        timestamp = time.time()

    return {
        name: value,
        'variable': name,
        'value': value,
        'base': base,
        'timestamp': timestamp,
    }


class FactoryNode:
    node_label = 'Demo'
    node_tag = 'Demo'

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

    node_label = 'Demo'
    node_tag = 'Demo'

    def __init__(self):
        self._opencv_setting_dict = {}
        self._last_emit_time = None
        self._last_output = None
        self._rng = random.Random()
        self._tag_period = None
        self._tag_randomness = None
        self._tag_variable = None
        self._tag_value = None
        self._tag_preview = None

    def add_node(self, parent, node_id, pos=None, opencv_setting_dict=None,
                 callback=None):
        if pos is None:
            pos = [0, 0]
        self._opencv_setting_dict = opencv_setting_dict or {}
        w = self._opencv_setting_dict.get('input_window_width', 240)

        tag = str(node_id) + ':' + self.node_tag
        self.tag_node_name = tag

        self._tag_period = tag + ':PeriodValue'
        self._tag_randomness = tag + ':RandomnessValue'
        self._tag_variable = tag + ':VariableNameValue'
        self._tag_value = tag + ':ValueValue'
        self._tag_preview = tag + ':PreviewValue'

        tag_out = tag + ':' + self.TYPE_JSON + ':Output01'
        tag_out_val = tag + ':' + self.TYPE_JSON + ':Output01Value'

        with dpg.node(tag=tag, parent=parent, label=self.node_label, pos=pos):

            with dpg.node_attribute(
                tag=tag + ':PeriodAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_slider_float(
                    tag=self._tag_period,
                    label='Period (s)',
                    default_value=DEFAULT_PERIOD_S,
                    min_value=MIN_PERIOD_S,
                    max_value=MAX_PERIOD_S,
                    format='%.1f',
                    width=w - 80,
                )

            with dpg.node_attribute(
                tag=tag + ':RandomnessAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_slider_float(
                    tag=self._tag_randomness,
                    label='Randomness',
                    default_value=DEFAULT_RANDOMNESS,
                    min_value=0.0,
                    max_value=MAX_RANDOMNESS,
                    format='%.1f',
                    width=w - 80,
                )

            with dpg.node_attribute(
                tag=tag + ':VariableNameAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_input_text(
                    tag=self._tag_variable,
                    label='Variable',
                    default_value=DEFAULT_VARIABLE_NAME,
                    width=w - 80,
                )

            with dpg.node_attribute(
                tag=tag + ':ValueAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_input_int(
                    tag=self._tag_value,
                    label='Value',
                    default_value=DEFAULT_VALUE,
                    width=w - 80,
                )

            with dpg.node_attribute(
                tag=tag_out,
                attribute_type=dpg.mvNode_Attr_Output,
            ):
                dpg.add_text(tag=tag_out_val, default_value='JSON Output')
                dpg.add_text(tag=self._tag_preview, default_value='')

        return self

    def _read_controls(self):
        period = DEFAULT_PERIOD_S
        randomness = DEFAULT_RANDOMNESS
        variable = DEFAULT_VARIABLE_NAME
        value = DEFAULT_VALUE
        try:
            period = float(dpg_get_value(self._tag_period))
            randomness = float(dpg_get_value(self._tag_randomness))
            variable = str(dpg_get_value(self._tag_variable))
            value = int(dpg_get_value(self._tag_value))
        except (SystemError, AttributeError, TypeError, ValueError):
            pass
        period = min(max(period, MIN_PERIOD_S), MAX_PERIOD_S)
        return period, randomness, variable, value

    def update(self, node_id, connection_list, node_image_dict, node_result_dict,
               node_audio_dict):
        period, randomness, variable, value = self._read_controls()
        now = time.time()

        due = (self._last_emit_time is None
               or now - self._last_emit_time >= period)
        if due:
            self._last_output = generate_sample(
                variable, value, randomness, self._rng, timestamp=now)
            self._last_emit_time = now
            try:
                dpg_set_value(
                    self._tag_preview,
                    f'{self._last_output["variable"]} = '
                    f'{self._last_output["value"]}',
                )
            except (SystemError, AttributeError):
                pass

        return {'image': None, 'json': self._last_output, 'audio': None}

    def close(self, node_id):
        self._last_output = None
        self._last_emit_time = None

    def get_setting_dict(self, node_id):
        tag = self.tag_node_name
        pos = dpg.get_item_pos(tag)
        d = {'ver': self._ver, 'pos': pos}
        for k in (self._tag_period, self._tag_randomness, self._tag_variable,
                  self._tag_value):
            try:
                d[k] = dpg_get_value(k)
            except (SystemError, AttributeError):
                pass
        return d

    def set_setting_dict(self, node_id, setting_dict):
        for k in (self._tag_period, self._tag_randomness, self._tag_variable,
                  self._tag_value):
            if k in setting_dict:
                try:
                    dpg_set_value(k, setting_dict[k])
                except (SystemError, AttributeError):
                    pass
