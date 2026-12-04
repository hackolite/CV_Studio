#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Ntfy node — pushes notifications to a phone through an ntfy server.

ntfy (https://ntfy.sh) is a simple HTTP pub/sub service: an HTTP ``POST`` on a
topic URL delivers a push notification to every phone subscribed to that topic
with the ntfy Android / iOS application.

The node reads the ``actions.Ntfy`` entry of an agent's Super JSON::

    {"actions": {"Ntfy": {"enabled": true,
                          "type": "high",
                          "title": "temp1_celsius",
                          "message": "temp1_celsius rose to 17.0 (+41%)",
                          "tags": ["thermometer"]}}}

``type`` is the ntfy priority (``min``, ``low``, ``default``, ``high``,
``urgent``). The URL and the default type can also be set on the node itself.

The **Role** field (e.g. ``pompiers``, ``police``, ``samu``, ``mairie``) lets
an agent address several Ntfy nodes independently: when a role is set the node
only consumes ``actions.<role>``; when it is empty it consumes ``actions.Ntfy``
(the agent's most severe alert). The role is advertised to the agent through
``get_tool_template()``.

The node also accepts a plain ``{"BOOL": true}`` trigger JSON, in which case
the node's own type / title are used.
"""

import json
import logging
import threading
import time

import requests
import dearpygui.dearpygui as dpg

from node_editor.util import dpg_get_value, dpg_set_value
from node.basenode import Node as BaseNode

_LOG = logging.getLogger(__name__)

NTFY_TYPES = ['min', 'low', 'default', 'high', 'urgent']
DEFAULT_TYPE = 'default'
DEFAULT_URL = 'https://ntfy.sh/cv_studio'
DEFAULT_TITLE = 'CV Studio'
DEFAULT_ROLE = ''
ROLE_SUGGESTIONS = ['', 'pompiers', 'police', 'samu', 'mairie', 'gestionnaire',
                    'prefecture']
REQUEST_TIMEOUT_S = 10

_TOOL_TEMPLATE = {
    'tool_name': 'Ntfy',
    'description': (
        'Sends a push notification to a phone through ntfy. '
        'Omit the action (or set enabled=false) to send nothing.'
    ),
    'parameters': {
        'enabled': 'boolean',
        'type': 'string — one of ' + ', '.join(NTFY_TYPES),
        'title': 'string',
        'message': 'string',
        'tags': 'list of strings (ntfy emoji short codes)',
    },
}


def normalize_type(value, fallback=DEFAULT_TYPE):
    """Map a free-form type/priority to one of ``NTFY_TYPES``."""
    if isinstance(value, bool):
        return fallback
    if isinstance(value, (int, float)):
        idx = int(value) - 1
        if 0 <= idx < len(NTFY_TYPES):
            return NTFY_TYPES[idx]
        return fallback
    text = str(value or '').strip().lower()
    aliases = {
        'info': 'low',
        'warning': 'high',
        'warn': 'high',
        'alert': 'urgent',
        'critical': 'urgent',
        'max': 'urgent',
        'normal': 'default',
    }
    text = aliases.get(text, text)
    return text if text in NTFY_TYPES else fallback


def build_request(url, action, default_type=DEFAULT_TYPE,
                  default_title=DEFAULT_TITLE):
    """Return ``(url, headers, body)`` for the ntfy POST, or ``None``.

    ``None`` means nothing should be sent (missing URL, disabled action or
    empty message).
    """
    url = (url or '').strip()
    if not url or not isinstance(action, dict):
        return None
    if not action.get('enabled', True):
        return None

    message = str(action.get('message') or '').strip()
    if not message:
        return None

    headers = {
        'Priority': normalize_type(action.get('type'), default_type),
        'Title': str(action.get('title') or default_title),
    }
    tags = action.get('tags')
    if isinstance(tags, str):
        tags = [tags]
    if isinstance(tags, (list, tuple)) and tags:
        headers['Tags'] = ','.join(str(t) for t in tags)

    # ntfy headers must be latin-1 encodable; fall back to the body only.
    for key in list(headers):
        try:
            headers[key].encode('latin-1')
        except UnicodeEncodeError:
            headers[key] = headers[key].encode('ascii', 'ignore').decode()

    return url, headers, message.encode('utf-8')


def _post_worker(url, headers, body, status_cb=None):
    try:
        response = requests.post(url, data=body, headers=headers,
                                 timeout=REQUEST_TIMEOUT_S)
        response.raise_for_status()
        _LOG.info('[Ntfy] Sent %s notification to %s', headers.get('Priority'), url)
        if status_cb:
            status_cb(f'[*] Sent ({headers.get("Priority")})')
    except requests.RequestException as exc:
        _LOG.error('[Ntfy] Failed to send notification: %s', exc)
        if status_cb:
            status_cb(f'[!] ERROR: {exc}')


class FactoryNode:
    node_label = 'Ntfy'
    node_tag = 'Ntfy'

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
    node_label = 'Ntfy'
    node_tag = 'Ntfy'

    # Title bar blinks white while an action is active (same look as the
    # trigger nodes, e.g. ObjDetCount).
    WHITE_COLOR = (255, 255, 255, 255)
    TEXT_COLOR_BLACK = (0, 0, 0, 255)
    BLINK_CYCLE_DURATION = 1.0
    WHITE_PHASE_DURATION = 0.5
    MIN_BLINK_DURATION = 3.0

    def __init__(self):
        self._opencv_setting_dict = {}
        self._white_theme = None
        self._original_theme = None
        self._blink_active = False
        self._blink_start = None
        self._blink_last_active = 0.0
        self._last_output = {}
        self._last_sent_key = None
        self._previous_bool = False
        self._tag_url = None
        self._tag_type = None
        self._tag_title = None
        self._tag_role = None
        self._tag_status = None
        self._tag_received = None

    def get_role(self):
        role = self._get_widget(self._tag_role, DEFAULT_ROLE)
        return str(role or '').strip().lower()

    def get_tool_template(self):
        template = dict(_TOOL_TEMPLATE)
        role = self.get_role()
        if role:
            template['role'] = role
            template['description'] = (
                f'{_TOOL_TEMPLATE["description"]} This node notifies: {role}.')
        return template

    def add_node(self, parent, node_id, pos=None, opencv_setting_dict=None,
                 callback=None):
        if pos is None:
            pos = [0, 0]
        self._opencv_setting_dict = opencv_setting_dict or {}
        w = self._opencv_setting_dict.get('process_width', 280)

        tag = str(node_id) + ':' + self.node_tag
        self.tag_node_name = tag

        tag_in = tag + ':' + self.TYPE_JSON + ':Input01'
        tag_in_val = tag + ':' + self.TYPE_JSON + ':Input01Value'
        tag_out = tag + ':' + self.TYPE_JSON + ':Output01'
        tag_out_val = tag + ':' + self.TYPE_JSON + ':Output01Value'

        self._tag_url = tag + ':UrlValue'
        self._tag_type = tag + ':TypeValue'
        self._tag_title = tag + ':TitleValue'
        self._tag_role = tag + ':RoleValue'
        self._tag_status = tag + ':StatusValue'
        self._tag_received = tag + ':ReceivedValue'

        with dpg.node(tag=tag, parent=parent, label=self.node_label, pos=pos):

            with dpg.node_attribute(
                tag=tag_in,
                attribute_type=dpg.mvNode_Attr_Input,
            ):
                dpg.add_text(tag=tag_in_val, default_value='Agent / trigger JSON')

            with dpg.node_attribute(
                tag=tag + ':RoleAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_input_text(
                    tag=self._tag_role,
                    label='Role',
                    default_value=DEFAULT_ROLE,
                    hint='pompiers, police, samu, mairie...',
                    width=w - 60,
                )

            with dpg.node_attribute(
                tag=tag + ':TypeAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_combo(
                    tag=self._tag_type,
                    label='Type',
                    items=NTFY_TYPES,
                    default_value=DEFAULT_TYPE,
                    width=w - 60,
                )

            with dpg.node_attribute(
                tag=tag + ':UrlAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_input_text(
                    tag=self._tag_url,
                    label='URL',
                    default_value=DEFAULT_URL,
                    hint='https://ntfy.sh/<topic>',
                    width=w - 60,
                )

            with dpg.node_attribute(
                tag=tag + ':TitleAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_input_text(
                    tag=self._tag_title,
                    label='Title',
                    default_value=DEFAULT_TITLE,
                    width=w - 60,
                )

            with dpg.node_attribute(
                tag=tag + ':ReceivedAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_input_text(
                    tag=self._tag_received,
                    default_value='',
                    multiline=True,
                    readonly=True,
                    width=w,
                    height=80,
                )

            with dpg.node_attribute(
                tag=tag + ':StatusAttr',
                attribute_type=dpg.mvNode_Attr_Static,
            ):
                dpg.add_text(tag=self._tag_status, default_value='[*] READY')

            with dpg.node_attribute(
                tag=tag_out,
                attribute_type=dpg.mvNode_Attr_Output,
            ):
                dpg.add_text(tag=tag_out_val, default_value='JSON Output')

        self._create_white_theme()
        return self

    def _create_white_theme(self):
        try:
            with dpg.theme() as white_theme:
                with dpg.theme_component(dpg.mvNode):
                    for col in (dpg.mvNodeCol_TitleBar, dpg.mvNodeCol_TitleBarHovered,
                                dpg.mvNodeCol_TitleBarSelected):
                        dpg.add_theme_color(col, self.WHITE_COLOR,
                                            category=dpg.mvThemeCat_Nodes)
                    dpg.add_theme_color(dpg.mvThemeCol_Text, self.TEXT_COLOR_BLACK,
                                        category=dpg.mvThemeCat_Core)
            self._white_theme = white_theme
        except (SystemError, AttributeError):
            self._white_theme = None

    def _bind_theme(self, theme):
        try:
            dpg.bind_item_theme(self.tag_node_name, theme)
        except (SystemError, AttributeError):
            pass

    def _handle_blink(self, active, now=None):
        """Blink the title bar white/original while an action is active.

        A boolean trigger activates the node for a single tick, so blinking
        is held for ``MIN_BLINK_DURATION`` after the last active tick.
        """
        now = time.time() if now is None else now
        if active:
            if not self._blink_active:
                self._blink_active = True
                self._blink_start = now
                if self._original_theme is None:
                    try:
                        self._original_theme = dpg.get_item_theme(self.tag_node_name)
                    except (SystemError, AttributeError):
                        self._original_theme = None
            self._blink_last_active = now
        elif self._blink_active and now - self._blink_last_active >= self.MIN_BLINK_DURATION:
            self._blink_active = False
            self._blink_start = None
            self._bind_theme(self._original_theme)
        if self._blink_active:
            phase = (now - self._blink_start) % self.BLINK_CYCLE_DURATION
            self._bind_theme(self._white_theme if phase < self.WHITE_PHASE_DURATION
                             else self._original_theme)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _set_status(self, text):
        try:
            dpg_set_value(self._tag_status, text)
        except (SystemError, AttributeError):
            pass

    def _get_widget(self, item_tag, fallback):
        try:
            value = dpg_get_value(item_tag)
            return value if value is not None else fallback
        except (SystemError, AttributeError):
            return fallback

    def _extract_action(self, data):
        """Return the Ntfy action dict carried by ``data``, or ``{}``."""
        if not isinstance(data, dict):
            return {}
        actions = data.get('actions')
        if isinstance(actions, dict):
            role = self.get_role()
            action = actions.get(role) if role else actions.get('Ntfy')
            return action if isinstance(action, dict) else {}

        # Plain boolean trigger: fire on the rising edge only.
        bool_value = data.get('BOOL')
        if isinstance(bool_value, bool):
            rising = bool_value and not self._previous_bool
            self._previous_bool = bool_value
            if rising:
                return {
                    'enabled': True,
                    'message': str(data.get('message') or 'Trigger activated'),
                }
        return {}

    def send(self, action):
        """Send ``action`` once; identical consecutive actions are not resent."""
        url = str(self._get_widget(self._tag_url, DEFAULT_URL))
        default_type = normalize_type(self._get_widget(self._tag_type, DEFAULT_TYPE))
        default_title = str(self._get_widget(self._tag_title, DEFAULT_TITLE))

        request = build_request(url, action, default_type, default_title)
        if request is None:
            return False

        dedup_key = json.dumps([request[0], request[1], request[2].decode('utf-8')],
                               sort_keys=True)
        if dedup_key == self._last_sent_key:
            return False
        self._last_sent_key = dedup_key

        self._set_status(f'[>] Sending ({request[1]["Priority"]})...')
        threading.Thread(
            target=_post_worker,
            args=(request[0], request[1], request[2], self._set_status),
            daemon=True,
        ).start()
        return True

    # ------------------------------------------------------------------
    # update()
    # ------------------------------------------------------------------

    def update(self, node_id, connection_list, node_image_dict, node_result_dict,
               node_audio_dict):
        tag_in = self.tag_node_name + ':' + self.TYPE_JSON + ':Input01'

        data = None
        for conn in connection_list:
            if conn[1] == tag_in:
                src_key = ':'.join(conn[0].split(':')[:2])
                data = node_result_dict.get(src_key)
                break

        action = self._extract_action(data)
        self._handle_blink(bool(action))
        if action:
            sent = self.send(action)
            self._last_output = dict(action, sent=sent)
            try:
                dpg_set_value(self._tag_received,
                              json.dumps(action, indent=2, ensure_ascii=False))
            except (SystemError, AttributeError):
                pass
        elif isinstance(data, dict):
            # Super JSON received but the agent chose not to notify.
            self._last_output = {'enabled': False}
            self._last_sent_key = None
            try:
                dpg_set_value(self._tag_received, '{"enabled": false}')
            except (SystemError, AttributeError):
                pass

        return {'image': None, 'json': self._last_output, 'audio': None}

    def close(self, node_id):
        pass

    def get_setting_dict(self, node_id):
        tag = self.tag_node_name
        pos = dpg.get_item_pos(tag)
        d = {'ver': self._ver, 'pos': pos}
        for k in (self._tag_url, self._tag_type, self._tag_title, self._tag_role):
            try:
                d[k] = dpg_get_value(k)
            except (SystemError, AttributeError):
                pass
        return d

    def set_setting_dict(self, node_id, setting_dict):
        for k in (self._tag_url, self._tag_type, self._tag_title, self._tag_role):
            if k in setting_dict:
                try:
                    dpg_set_value(k, setting_dict[k])
                except (SystemError, AttributeError):
                    pass
