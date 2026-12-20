#!/usr/bin/env python3
# Copyright (C) 2026 Brian McGuire
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

import sys
import copy
import json
import os
import struct
import time
import subprocess
import signal
import socket
import select
import re
import grp
import getpass
from pathlib import Path
import evdev

__version__ = "1.2.0"

# --- DEVICE & PROTOCOL CONSTANTS ---
VALVE_VENDOR_ID = 0x28DE
STEAM_VIRTUAL_GAMEPAD_PID = 0x11FF
# 2026 Steam Controller (Triton/Ibex): Wired USB-C, Bluetooth LE, 2.4GHz Wireless Puck
TRITON_PIDS = frozenset({0x1302, 0x1303, 0x1304})
TRITON_STATE_REPORT_IDS = (0x42, 0x45)
TRITON_IDLE_RELEASE_TIMEOUT = 1.5  # seconds without HID reports before releasing held buttons

# Physical clickable buttons in Triton input reports (0x42 / 0x45, uint32 LE at byte offset 2).
# Capacitive touch bits (joystick, trackpad, and grip touch) are excluded so resting hands on
# the controller cannot accidentally capture or trigger push-to-talk.
TRITON_BUTTON_NAMES = {
    0x00000001: "A",
    0x00000002: "B",
    0x00000004: "X",
    0x00000008: "Y",
    0x00000010: "QAM",
    0x00000020: "R3 (Right Stick Click)",
    0x00000040: "View",
    0x00000080: "R4 (Right Grip Upper)",
    0x00000100: "R5 (Right Grip Lower)",
    0x00000200: "RB (Right Bumper)",
    0x00000400: "D-Pad Down",
    0x00000800: "D-Pad Right",
    0x00001000: "D-Pad Left",
    0x00002000: "D-Pad Up",
    0x00004000: "Menu",
    0x00008000: "L3 (Left Stick Click)",
    0x00010000: "Steam",
    0x00020000: "L4 (Left Grip Upper)",
    0x00040000: "L5 (Left Grip Lower)",
    0x00080000: "LB (Left Bumper)",
    0x00400000: "Right Trackpad Click",
    0x00800000: "RT (Right Trigger Click)",
    0x04000000: "Left Trackpad Click",
    0x08000000: "LT (Left Trigger Click)",
}

TRITON_PHYSICAL_BUTTON_MASK = 0
for _bit in TRITON_BUTTON_NAMES:
    TRITON_PHYSICAL_BUTTON_MASK |= _bit

# ACPI / system power buttons that should not clutter the PTT device list
SYSTEM_POWER_KEYS = frozenset({
    code for name in (
        'KEY_POWER', 'KEY_POWER2', 'KEY_SLEEP', 'KEY_WAKEUP', 'KEY_SUSPEND', 'KEY_RESTART'
    )
    if (code := getattr(evdev.ecodes, name, None)) is not None
})

GAMEPAD_BUTTON_CODES = frozenset({
    code for name in (
        'BTN_SOUTH', 'BTN_GAMEPAD', 'BTN_JOYSTICK', 'BTN_TRIGGER', 'BTN_A'
    )
    if (code := getattr(evdev.ecodes, name, None)) is not None
})

ABS_HAT_CODES = frozenset({
    code for name in ('ABS_HAT0X', 'ABS_HAT0Y')
    if (code := getattr(evdev.ecodes, name, None)) is not None
})

ABS_TRIGGER_CODES = frozenset({
    code for name in ('ABS_Z', 'ABS_RZ')
    if (code := getattr(evdev.ecodes, name, None)) is not None
})

ABS_HAT_NAMES = {
    (getattr(evdev.ecodes, 'ABS_HAT0X', 16), -1): "D-Pad Left",
    (getattr(evdev.ecodes, 'ABS_HAT0X', 16), 1): "D-Pad Right",
    (getattr(evdev.ecodes, 'ABS_HAT0Y', 17), -1): "D-Pad Up",
    (getattr(evdev.ecodes, 'ABS_HAT0Y', 17), 1): "D-Pad Down",
}

ABS_TRIGGER_NAMES = {
    getattr(evdev.ecodes, 'ABS_Z', 2): "Left Trigger",
    getattr(evdev.ecodes, 'ABS_RZ', 5): "Right Trigger",
}

from PyQt6.QtWidgets import (QApplication, QSystemTrayIcon, QMenu, QDialog, 
                             QVBoxLayout, QHBoxLayout, QLabel, QComboBox, QPushButton, 
                             QDialogButtonBox, QMessageBox, QListWidget, QListWidgetItem,
                             QGroupBox)
from PyQt6.QtGui import QIcon, QAction, QPixmap, QPainter, QColor, QPen
from PyQt6.QtCore import QThread, pyqtSignal, QTimer, QSocketNotifier, Qt

# --- CONFIGURATION PATHS ---
CONFIG_DIR = Path(os.getenv('XDG_CONFIG_HOME', Path.home() / '.config')) / 'plasma-ptt'
CONFIG_FILE = CONFIG_DIR / 'config.json'

def load_config():
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, 'r') as f:
                return json.load(f)
        except json.JSONDecodeError:
            pass
    return None


# --- TRITON (STEAM CONTROLLER 2) DIRECT HID HELPERS ---
def parse_triton_buttons(data: bytes):
    """Extract the physical button bitmask from a Triton 0x42 / 0x45 HID report, or None."""
    if len(data) < 6 or data[0] not in TRITON_STATE_REPORT_IDS:
        return None
    raw_buttons = struct.unpack_from('<I', data, 2)[0]
    return raw_buttons & TRITON_PHYSICAL_BUTTON_MASK


def _parse_hidraw_uevent(uevent_path: Path):
    """Parse key=value pairs from /sys/class/hidraw/hidrawN/device/uevent."""
    info = {}
    try:
        for line in uevent_path.read_text(errors='ignore').splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                info[k.strip()] = v.strip()
    except OSError:
        return None
    hid_id = info.get('HID_ID', '')
    parts = hid_id.split(':')
    if len(parts) != 3:
        return None
    try:
        bustype = int(parts[0], 16)
        vendor = int(parts[1], 16)
        product = int(parts[2], 16)
    except ValueError:
        return None
    return {
        'bustype': bustype,
        'vendor': vendor,
        'product': product,
        'name': info.get('HID_NAME', ''),
        'phys': info.get('HID_PHYS', ''),
        'uniq': info.get('HID_UNIQ', ''),
    }


def find_triton_hidraw_nodes():
    """Return all readable /dev/hidraw* nodes belonging to a Valve Triton Steam Controller."""
    sys_hidraw = Path('/sys/class/hidraw')
    if not sys_hidraw.exists():
        return []

    def _hidraw_sort_key(p: Path):
        m = re.search(r'(\d+)$', p.name)
        return int(m.group(1)) if m else 999999

    nodes = []
    for entry in sorted(sys_hidraw.iterdir(), key=_hidraw_sort_key):
        uevent = entry / 'device' / 'uevent'
        meta = _parse_hidraw_uevent(uevent)
        if not meta:
            continue
        if meta['vendor'] != VALVE_VENDOR_ID or meta['product'] not in TRITON_PIDS:
            continue
        dev_path = f"/dev/{entry.name}"
        try:
            fd = os.open(dev_path, os.O_RDONLY | os.O_NONBLOCK)
            os.close(fd)
        except OSError:
            continue
        meta['path'] = dev_path
        nodes.append(meta)
    return nodes


# --- EVDEV DISCOVERY, FILTERING, AND NAMING ---
def _is_gamepad_caps(key_codes, abs_codes):
    return bool(key_codes & GAMEPAD_BUTTON_CODES) or bool(abs_codes & ABS_HAT_CODES)


def _is_mouse_caps(key_codes, rel_codes):
    btn_left = getattr(evdev.ecodes, 'BTN_LEFT', 272)
    rel_x = getattr(evdev.ecodes, 'REL_X', 0)
    rel_y = getattr(evdev.ecodes, 'REL_Y', 1)
    return btn_left in key_codes and (rel_x in rel_codes or rel_y in rel_codes)


def _is_keyboard_caps(key_codes):
    key_a = getattr(evdev.ecodes, 'KEY_A', 30)
    key_z = getattr(evdev.ecodes, 'KEY_Z', 44)
    key_enter = getattr(evdev.ecodes, 'KEY_ENTER', 28)
    return key_a in key_codes and key_z in key_codes and key_enter in key_codes


def _classify_evdev_device(key_codes, abs_codes, rel_codes):
    """Return (category_order, type_label) based on actual evdev capabilities."""
    if _is_gamepad_caps(key_codes, abs_codes):
        return (0, 'Controller')
    if _is_mouse_caps(key_codes, rel_codes):
        return (1, 'Mouse')
    if _is_keyboard_caps(key_codes):
        return (2, 'Keyboard')
    return (3, 'HID')


def _has_capturable_input(dev, caps):
    """Return True if an evdev device can produce usable button/trigger events."""
    if (dev.phys or '').upper() == 'ALSA':
        return False

    key_codes = set(caps.get(evdev.ecodes.EV_KEY, []))
    abs_entries = caps.get(evdev.ecodes.EV_ABS, [])
    abs_codes = {item[0] if isinstance(item, tuple) else item for item in abs_entries}

    # Hide Valve Triton (Steam Controller 2) lizard-mode Mouse/Keyboard sub-devices:
    # they go silent once Steam claims hidraw and create 8 confusing duplicate entries
    # on the 4-slot wireless Puck. Direct HID covers the controller cleanly instead.
    if (dev.info.vendor == VALVE_VENDOR_ID
            and dev.info.product in TRITON_PIDS
            and not _is_gamepad_caps(key_codes, abs_codes)):
        return False

    usable_keys = key_codes - SYSTEM_POWER_KEYS
    usable_hats = abs_codes & ABS_HAT_CODES
    return bool(usable_keys or usable_hats)


def _build_by_id_map():
    """Map resolved /dev/input/eventN paths to their preferred /dev/input/by-id/ symlink."""
    by_id_dir = Path('/dev/input/by-id')
    mapping = {}
    if not by_id_dir.exists():
        return mapping

    def _priority(name: str):
        if name.endswith(('-event-joystick', '-event-kbd', '-event-mouse')):
            return 0
        if '-event' in name:
            return 1
        return 2

    for path in sorted(by_id_dir.iterdir(), key=lambda p: (_priority(p.name), p.name)):
        if not path.is_symlink() and not path.is_file():
            continue
        try:
            resolved = str(path.resolve())
        except OSError:
            continue
        if not re.match(r'^/dev/input/event\d+$', resolved):
            continue
        if resolved not in mapping:
            mapping[resolved] = str(path)
    return mapping


def _extract_interface_tag(by_id_path, phys, uniq, event_path):
    """Extract a concise disambiguator when multiple devices share the same display name."""
    if by_id_path:
        m = re.search(r'(if\d+)', Path(by_id_path).name)
        if m:
            return m.group(1)
    if phys:
        m = re.search(r'input(\d+)$', phys)
        if m:
            return f"if{int(m.group(1)):02d}"
    if uniq:
        return uniq[-8:]
    return Path(event_path).name


def _format_evdev_base_label(name, vendor, product, dtype):
    clean_name = (name or '').strip()
    if vendor == VALVE_VENDOR_ID and product == STEAM_VIRTUAL_GAMEPAD_PID:
        return f"Steam Virtual Gamepad ({clean_name}) [Controller]"

    lower = clean_name.lower()
    if dtype == 'Controller':
        if 'controller' in lower or 'gamepad' in lower:
            return clean_name
        return f"{clean_name} [Controller]"
    if dtype == 'Mouse':
        return clean_name if 'mouse' in lower else f"{clean_name} [Mouse]"
    if dtype == 'Keyboard':
        return clean_name if 'keyboard' in lower else f"{clean_name} [Keyboard]"
    return f"{clean_name} [HID]"


def enumerate_input_devices():
    """Discover all capturable input devices (Triton Direct HID + filtered evdev).

    Returns a sorted list of device descriptor dicts:
      - backend: 'hidraw_triton' | 'evdev'
      - label: unique human-readable label for the UI
      - category: 0=Controller, 1=Mouse, 2=Keyboard, 3=HID
      - device_path: /dev/input/by-id/... symlink if available, else None
      - event_path: live /dev/input/eventN (for evdev entries)
      - hidraw_paths: list of live /dev/hidrawN paths (for hidraw_triton entries)
      - device_match: stable matching metadata saved to config.json
      - is_gamepad: bool
    """
    devices = []

    # 1. Direct HID support for Valve Steam Controller (Triton/Ibex) - Puck, Wired, BLE
    triton_nodes = find_triton_hidraw_nodes()
    if triton_nodes:
        devices.append({
            'backend': 'hidraw_triton',
            'label': 'Valve Steam Controller (Direct HID) [Controller]',
            'category': 0,
            'device_path': None,
            'event_path': None,
            'hidraw_paths': [n['path'] for n in triton_nodes],
            'device_match': {
                'backend': 'hidraw_triton',
                'name': 'Valve Steam Controller',
                'vendor': VALVE_VENDOR_ID,
                'product': triton_nodes[0]['product'],
            },
            'is_gamepad': True,
        })

    # 2. All readable evdev devices (USB, PCI, virtual/uinput, Bluetooth)
    by_id_map = _build_by_id_map()

    def _event_sort_key(p: str):
        m = re.search(r'(\d+)$', p)
        return int(m.group(1)) if m else 999999

    evdev_entries = []
    for event_path in sorted(evdev.list_devices(), key=_event_sort_key):
        dev = None
        try:
            dev = evdev.InputDevice(event_path)
            caps = dev.capabilities()
            if not _has_capturable_input(dev, caps):
                continue

            key_codes = set(caps.get(evdev.ecodes.EV_KEY, []))
            abs_entries = caps.get(evdev.ecodes.EV_ABS, [])
            abs_codes = {item[0] if isinstance(item, tuple) else item for item in abs_entries}
            rel_codes = set(caps.get(evdev.ecodes.EV_REL, []))

            category, dtype = _classify_evdev_device(key_codes, abs_codes, rel_codes)
            by_id_path = by_id_map.get(event_path)
            base_label = _format_evdev_base_label(
                dev.name, dev.info.vendor, dev.info.product, dtype
            )

            evdev_entries.append({
                'backend': 'evdev',
                'base_label': base_label,
                'label': base_label,
                'category': category,
                'device_path': by_id_path,
                'event_path': event_path,
                'hidraw_paths': [],
                'device_match': {
                    'backend': 'evdev',
                    'name': dev.name,
                    'vendor': dev.info.vendor,
                    'product': dev.info.product,
                    'uniq': dev.uniq or '',
                    'phys': dev.phys or '',
                },
                'is_gamepad': (category == 0),
            })
        except (PermissionError, OSError):
            continue
        finally:
            if dev is not None:
                try:
                    dev.close()
                except Exception:
                    pass

    # Disambiguate any evdev entries that share the same base_label
    label_counts = {}
    for entry in evdev_entries:
        lbl = entry['base_label']
        label_counts[lbl] = label_counts.get(lbl, 0) + 1

    for entry in evdev_entries:
        if label_counts[entry['base_label']] > 1:
            dm = entry['device_match']
            tag = _extract_interface_tag(
                entry['device_path'], dm['phys'], dm['uniq'], entry['event_path']
            )
            entry['label'] = f"{entry['base_label']} ({tag})"
        entry.pop('base_label', None)
        devices.append(entry)

    # Sort: Controllers first (Direct HID first), then Mice, Keyboards, HID; alphabetical within group
    devices.sort(key=lambda d: (d['category'], 0 if d['backend'] == 'hidraw_triton' else 1, d['label'].lower()))
    return devices


def format_evdev_key_name(code: int) -> str:
    """Return a human-readable evdev key/button name like 'BTN_SIDE (275)'."""
    name = evdev.ecodes.BTN.get(code) or evdev.ecodes.KEY.get(code)
    if isinstance(name, list):
        name = name[0]
    if name:
        return f"{name} ({code})"
    return str(code)


def format_button_label(trigger: dict) -> str:
    """Format a trigger's button/axis into a readable UI label."""
    if not trigger:
        return "None"
    if trigger.get('button_name'):
        return str(trigger['button_name'])

    event_type = trigger.get('event_type', 'key')
    code = trigger.get('button_code')
    if event_type == 'hidraw_bit':
        return TRITON_BUTTON_NAMES.get(code, f"0x{code:08x}" if isinstance(code, int) else str(code))
    if event_type == 'abs_hat':
        return ABS_HAT_NAMES.get((code, trigger.get('abs_value')), f"Hat {code} ({trigger.get('abs_value')})")
    if event_type == 'abs_trigger':
        return ABS_TRIGGER_NAMES.get(code, f"Trigger {code}")
    if isinstance(code, int):
        return format_evdev_key_name(code)
    return str(code)


def _match_evdev_metadata(dev, match: dict) -> int:
    """Return a match score (0 = no match, higher = better match) for an InputDevice."""
    if not match:
        return 0
    if dev.info.vendor != match.get('vendor') or dev.info.product != match.get('product'):
        return 0
    if dev.name != match.get('name'):
        return 0

    match_uniq = match.get('uniq') or ''
    if match_uniq:
        if (dev.uniq or '') != match_uniq:
            return 0
        score = 3
    else:
        score = 2

    match_phys = match.get('phys') or ''
    dev_phys = dev.phys or ''
    if match_phys:
        if dev_phys == match_phys:
            score += 2
        else:
            # Allow matching the trailing /inputN interface if plugged into a different USB port
            m1 = re.search(r'/input(\d+)$', match_phys)
            m2 = re.search(r'/input(\d+)$', dev_phys)
            if m1 and m2 and m1.group(1) == m2.group(1):
                score += 1
            elif m1 and m2:
                return 0
    return score


def resolve_evdev_trigger_path(trigger: dict, scanned_devices=None):
    """Resolve a configured evdev trigger to a live /dev/input/eventN path, or None."""
    dev_path = trigger.get('device_path')
    if dev_path:
        p = Path(dev_path)
        if p.exists():
            try:
                return str(p.resolve())
            except OSError:
                pass

    match = trigger.get('device_match')
    if not match:
        return None

    best_path = None
    best_score = 0
    candidates = scanned_devices if scanned_devices is not None else evdev.list_devices()
    for item in candidates:
        if isinstance(item, tuple):
            event_path, dev_meta = item
            # dev_meta is a lightweight namespace/object with .info/.name/.uniq/.phys
            score = _match_evdev_metadata(dev_meta, match)
        else:
            event_path = item
            dev = None
            try:
                dev = evdev.InputDevice(event_path)
                score = _match_evdev_metadata(dev, match)
            except OSError:
                continue
            finally:
                if dev is not None:
                    try:
                        dev.close()
                    except Exception:
                        pass
        if score > best_score:
            best_score = score
            best_path = event_path
    return best_path


def trigger_identity_key(trigger: dict):
    """Return a hashable key identifying a trigger to prevent duplicates."""
    backend = trigger.get('backend') or (trigger.get('device_match') or {}).get('backend') or 'evdev'
    if backend == 'hidraw_triton':
        return (
            'hidraw_triton',
            trigger.get('event_type', 'hidraw_bit'),
            trigger.get('button_code'),
        )
    dm = trigger.get('device_match') or {}
    return (
        'evdev',
        trigger.get('device_path'),
        dm.get('vendor'),
        dm.get('product'),
        dm.get('name'),
        dm.get('uniq', ''),
        trigger.get('event_type', 'key'),
        trigger.get('button_code'),
        trigger.get('abs_value'),
    )


def format_trigger_device_name(trigger: dict) -> str:
    """Return a clean human-readable device name for a saved trigger config entry."""
    if not trigger:
        return "Unknown Device"

    backend = trigger.get('backend') or (trigger.get('device_match') or {}).get('backend') or 'evdev'
    if backend == 'hidraw_triton':
        return "Valve Steam Controller (Direct HID) [Controller]"

    dm = trigger.get('device_match') or {}
    if dm.get('vendor') == VALVE_VENDOR_ID and dm.get('product') == STEAM_VIRTUAL_GAMEPAD_PID:
        return f"Steam Virtual Gamepad ({dm.get('name', 'Microsoft X-Box 360 pad')}) [Controller]"

    dev_path = trigger.get('device_path')
    if dev_path:
        return get_friendly_device_name(dev_path)

    if dm.get('name'):
        return dm['name']
    return "Unknown Device"

class InputCaptureThread(QThread):
    captured = pyqtSignal(dict)
    error = pyqtSignal(str)

    def __init__(self, targets):
        """targets: list of device descriptor dicts from enumerate_input_devices()."""
        super().__init__()
        self.targets = targets or []
        self._running = True

    def stop(self):
        self._running = False

    def run(self):
        evdev_devices = {}   # fd -> (InputDevice, target_dict, abs_prev_values, abs_thresholds)
        hidraw_fds = {}      # fd -> (path, target_dict, prev_buttons)

        try:
            for target in self.targets:
                backend = target.get('backend', 'evdev')
                if backend == 'hidraw_triton':
                    for hpath in target.get('hidraw_paths', []):
                        try:
                            fd = os.open(hpath, os.O_RDONLY | os.O_NONBLOCK)
                        except OSError:
                            continue
                        # Drain buffered reports and capture baseline state if available
                        baseline = None
                        for _ in range(64):
                            try:
                                chunk = os.read(fd, 128)
                                if not chunk:
                                    break
                                parsed = parse_triton_buttons(chunk)
                                if parsed is not None:
                                    baseline = parsed
                            except BlockingIOError:
                                break
                            except OSError:
                                break
                        hidraw_fds[fd] = (hpath, target, baseline)
                else:
                    open_path = target.get('event_path') or target.get('device_path')
                    if not open_path:
                        continue
                    try:
                        dev = evdev.InputDevice(open_path)
                    except OSError:
                        continue

                    # Drain any stale queued events before listening
                    try:
                        while select.select([dev.fd], [], [], 0)[0]:
                            list(dev.read())
                    except (BlockingIOError, OSError):
                        pass

                    abs_prev = {}
                    abs_thresholds = {}
                    if target.get('is_gamepad'):
                        try:
                            caps = dev.capabilities()
                            for item in caps.get(evdev.ecodes.EV_ABS, []):
                                code = item[0] if isinstance(item, tuple) else item
                                if code in ABS_TRIGGER_CODES:
                                    info = item[1] if isinstance(item, tuple) else dev.absinfo(code)
                                    abs_prev[code] = info.value
                                    abs_thresholds[code] = (info.min + info.max) // 2
                                elif code in ABS_HAT_CODES:
                                    info = item[1] if isinstance(item, tuple) else dev.absinfo(code)
                                    abs_prev[code] = info.value
                        except OSError:
                            pass

                    evdev_devices[dev.fd] = (dev, target, abs_prev, abs_thresholds)

            if not evdev_devices and not hidraw_fds:
                self.error.emit("No readable input devices available for capture.")
                return

            start_time = time.monotonic()
            btn_left = getattr(evdev.ecodes, 'BTN_LEFT', 272)

            while self._running:
                all_fds = list(hidraw_fds.keys()) + list(evdev_devices.keys())
                if not all_fds:
                    break
                try:
                    ready, _, _ = select.select(all_fds, [], [], 0.2)
                except OSError:
                    break

                if not ready:
                    continue

                # Prioritize direct Triton HID over evdev (e.g. Steam Virtual Gamepad)
                # so pressing a Steam Controller button captures Direct HID directly.
                ready_set = set(ready)
                for fd in list(hidraw_fds.keys()):
                    if fd not in ready_set:
                        continue
                    hpath, target, prev_btns = hidraw_fds[fd]
                    for _ in range(64):
                        try:
                            data = os.read(fd, 128)
                        except BlockingIOError:
                            break
                        except OSError:
                            try:
                                os.close(fd)
                            except OSError:
                                pass
                            del hidraw_fds[fd]
                            break
                        if not data:
                            break
                        btns = parse_triton_buttons(data)
                        if btns is None:
                            continue
                        if prev_btns is None:
                            prev_btns = btns
                            hidraw_fds[fd] = (hpath, target, prev_btns)
                            continue
                        newly_pressed = btns & ~prev_btns
                        prev_btns = btns
                        hidraw_fds[fd] = (hpath, target, prev_btns)
                        if newly_pressed:
                            bit = newly_pressed & -newly_pressed
                            trigger = {
                                'backend': 'hidraw_triton',
                                'device_path': None,
                                'device_match': dict(target['device_match']),
                                'event_type': 'hidraw_bit',
                                'button_code': bit,
                                'button_name': TRITON_BUTTON_NAMES.get(bit, f"0x{bit:08x}"),
                            }
                            self.captured.emit(trigger)
                            return

                for fd in list(evdev_devices.keys()):
                    if fd not in ready_set:
                        continue
                    dev, target, abs_prev, abs_thresholds = evdev_devices[fd]
                    try:
                        events = list(dev.read())
                    except BlockingIOError:
                        continue
                    except OSError:
                        try:
                            dev.close()
                        except Exception:
                            pass
                        del evdev_devices[fd]
                        continue

                    for event in events:
                        if event.type == evdev.ecodes.EV_KEY and event.value == 1:
                            # Ignore the trailing/bounced click on the "Capture Button" UI button
                            if event.code == btn_left and (time.monotonic() - start_time) < 0.2:
                                continue
                            trigger = {
                                'backend': 'evdev',
                                'device_path': target.get('device_path'),
                                'device_match': dict(target['device_match']),
                                'event_type': 'key',
                                'button_code': event.code,
                                'button_name': format_evdev_key_name(event.code),
                            }
                            self.captured.emit(trigger)
                            return

                        if event.type == evdev.ecodes.EV_ABS and target.get('is_gamepad'):
                            if event.code in ABS_HAT_CODES:
                                prev_val = abs_prev.get(event.code, 0)
                                abs_prev[event.code] = event.value
                                if event.value in (-1, 1) and prev_val != event.value:
                                    trigger = {
                                        'backend': 'evdev',
                                        'device_path': target.get('device_path'),
                                        'device_match': dict(target['device_match']),
                                        'event_type': 'abs_hat',
                                        'button_code': event.code,
                                        'abs_value': event.value,
                                        'button_name': ABS_HAT_NAMES.get(
                                            (event.code, event.value),
                                            f"Hat {event.code} ({event.value})"
                                        ),
                                    }
                                    self.captured.emit(trigger)
                                    return
                            elif event.code in abs_thresholds:
                                thresh = abs_thresholds[event.code]
                                prev_val = abs_prev.get(event.code, 0)
                                abs_prev[event.code] = event.value
                                if prev_val < thresh <= event.value:
                                    trigger = {
                                        'backend': 'evdev',
                                        'device_path': target.get('device_path'),
                                        'device_match': dict(target['device_match']),
                                        'event_type': 'abs_trigger',
                                        'button_code': event.code,
                                        'abs_threshold': thresh,
                                        'button_name': ABS_TRIGGER_NAMES.get(
                                            event.code, f"Trigger {event.code}"
                                        ),
                                    }
                                    self.captured.emit(trigger)
                                    return
        except Exception as e:
            self.error.emit(str(e))
        finally:
            for fd in list(hidraw_fds.keys()):
                try:
                    os.close(fd)
                except OSError:
                    pass
            for dev, _, _, _ in list(evdev_devices.values()):
                try:
                    dev.close()
                except Exception:
                    pass


EvdevCaptureThread = InputCaptureThread


def create_microphone_icon(color_name):
    """Draws a microphone icon on the fly."""
    pixmap = QPixmap(64, 64)
    pixmap.fill(QColor("transparent"))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    
    color = QColor(color_name)
    pen = QPen(color)
    pen.setWidth(4)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    
    # Draw mic capsule
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawRoundedRect(24, 8, 16, 26, 8, 8)
    
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(pen)
    
    # Draw U shape stand
    painter.drawLine(16, 26, 16, 34)
    painter.drawLine(48, 26, 48, 34)
    painter.drawArc(16, 18, 32, 32, 180 * 16, 180 * 16)
    
    # Draw base
    painter.drawLine(32, 50, 32, 58)
    painter.drawLine(20, 58, 44, 58)
    
    # Add a slash for muted state
    if color_name == "crimson":
        # Create a transparent cutout behind the slash to improve legibility
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        clear_pen = QPen(Qt.GlobalColor.transparent)
        clear_pen.setWidth(8)
        clear_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(clear_pen)
        painter.drawLine(12, 12, 52, 52)
        
        # Draw the actual slash
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        pen.setWidth(4)
        painter.setPen(pen)
        painter.drawLine(12, 12, 52, 52)
        
    painter.end()
    return QIcon(pixmap)


def get_friendly_device_name(path_str):
    if not path_str:
        return "Unknown Device"

    dev = None
    try:
        dev = evdev.InputDevice(path_str)
        caps = dev.capabilities()
        key_codes = set(caps.get(evdev.ecodes.EV_KEY, []))
        abs_entries = caps.get(evdev.ecodes.EV_ABS, [])
        abs_codes = {item[0] if isinstance(item, tuple) else item for item in abs_entries}
        rel_codes = set(caps.get(evdev.ecodes.EV_REL, []))
        _, dtype = _classify_evdev_device(key_codes, abs_codes, rel_codes)
        return _format_evdev_base_label(dev.name, dev.info.vendor, dev.info.product, dtype)
    except Exception:
        # Fallback to cleaning up the path name when disconnected
        path = Path(path_str)
        name = path.name
        path_lower = name.lower()
        device_type = None
        if path_lower.endswith(('-event-joystick', '-joystick')) or 'gamepad' in path_lower:
            device_type = 'Controller'
        elif path_lower.endswith(('-event-kbd', '-kbd')):
            device_type = 'Keyboard'
        elif path_lower.endswith(('-event-mouse', '-mouse')):
            device_type = 'Mouse'

        if name.startswith('usb-'):
            name = name[4:]
        if name.startswith('pci-'):
            name = name[4:]
        for suffix in ['-event-joystick', '-event-mouse', '-event-kbd', '-event', '-joystick', '-mouse', '-kbd']:
            if name.endswith(suffix):
                name = name[:-len(suffix)]
                break
        name = name.replace('_', ' ')
        if device_type and device_type.lower() not in name.lower():
            return f"{name} [{device_type}] (Disconnected)"
        return f"{name} (Disconnected)"
    finally:
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass


class SetupDialog(QDialog):
    capture_started = pyqtSignal()
    capture_finished = pyqtSignal()
    preview_config_changed = pyqtSignal(dict)

    def __init__(self, current_config=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Plasma PTT Setup")
        self.setWindowIcon(create_microphone_icon("dodgerblue"))
        self.setMinimumWidth(520)

        self.current_config = current_config or {}
        self.devices = list(self.current_config.get('devices', []))
        # Migrate old config format
        if not self.devices and 'device_path' in self.current_config and 'button_code' in self.current_config:
            self.devices.append({
                'device_path': self.current_config['device_path'],
                'button_code': self.current_config['button_code']
            })

        self.available_devices = []
        self.selected_device = None         # None means Auto-detect across all devices
        self.toggle_selected_device = None  # None means Auto-detect across all devices
        self.last_captured_label = None
        self.capture_thread = None

        layout = QVBoxLayout(self)

        # --- Group 1: PTT Input Devices ---
        input_group = QGroupBox("Push-to-Talk Input Devices")
        input_layout = QVBoxLayout()

        input_layout.addWidget(QLabel("Currently Configured Triggers:"))
        self.devices_list = QListWidget()
        self.refresh_devices_list()
        input_layout.addWidget(self.devices_list)

        self.remove_btn = QPushButton("Remove Selected Device")
        self.remove_btn.clicked.connect(self.remove_selected_device)
        input_layout.addWidget(self.remove_btn)

        add_label = QLabel("<b>Add New Trigger</b>")
        add_label.setContentsMargins(0, 10, 0, 5)
        input_layout.addWidget(add_label)

        h_layout1 = QHBoxLayout()
        h_layout1.addWidget(QLabel("Hardware Device:"))
        self.device_combo = QComboBox()
        self.device_combo.currentIndexChanged.connect(self.on_device_changed)
        h_layout1.addWidget(self.device_combo, stretch=1)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.setToolTip("Rescan connected input devices and controllers")
        self.refresh_btn.clicked.connect(self.populate_devices)
        h_layout1.addWidget(self.refresh_btn)
        input_layout.addLayout(h_layout1)

        h_layout2 = QHBoxLayout()
        h_layout2.addWidget(QLabel("Target Button:"))
        self.code_label = QLabel(f"<b>{self.last_captured_label if self.last_captured_label else 'None'}</b>")
        h_layout2.addWidget(self.code_label, stretch=1)
        self.capture_btn = QPushButton("Capture Button")
        self.capture_btn.clicked.connect(self.toggle_capture)
        h_layout2.addWidget(self.capture_btn)
        input_layout.addLayout(h_layout2)

        input_group.setLayout(input_layout)
        layout.addWidget(input_group)

        # --- Group 1.5: Master Enable/Disable Toggle ---
        toggle_group = QGroupBox("Master Enable/Disable Toggle")
        toggle_layout = QVBoxLayout()
        desc_label = QLabel("Set an optional global hotkey to pause Push-to-Talk and leave your microphone open:")
        desc_label.setWordWrap(True)
        toggle_layout.addWidget(desc_label)

        self.toggle_trigger = self.current_config.get('toggle_trigger', None)
        self.toggle_display_label = QLabel(self._format_toggle_text())
        self.toggle_display_label.setWordWrap(True)
        toggle_layout.addWidget(self.toggle_display_label)

        t_h_layout1 = QHBoxLayout()
        t_h_layout1.addWidget(QLabel("Target Device:"))
        self.toggle_device_combo = QComboBox()
        self.toggle_device_combo.currentIndexChanged.connect(self.on_toggle_device_changed)
        t_h_layout1.addWidget(self.toggle_device_combo, stretch=1)
        toggle_layout.addLayout(t_h_layout1)

        t_h_layout = QHBoxLayout()
        self.toggle_capture_btn = QPushButton("Capture Toggle Button")
        self.toggle_capture_btn.clicked.connect(self.start_toggle_capture)
        t_h_layout.addWidget(self.toggle_capture_btn)

        self.toggle_clear_btn = QPushButton("Clear Toggle Button")
        self.toggle_clear_btn.clicked.connect(self.clear_toggle_trigger)
        t_h_layout.addWidget(self.toggle_clear_btn)
        toggle_layout.addLayout(t_h_layout)

        toggle_group.setLayout(toggle_layout)
        layout.addWidget(toggle_group)

        # --- Group 2: Microphone Selection ---
        mic_group = QGroupBox("Microphone Configuration")
        mic_layout = QVBoxLayout()
        mic_layout.addWidget(QLabel("Select the audio source to mute/unmute (falls back to system default):"))
        self.mic_combo = QComboBox()
        self.populate_mics()
        self.mic_combo.currentIndexChanged.connect(self._emit_preview_config)
        mic_layout.addWidget(self.mic_combo)

        mic_group.setLayout(mic_layout)
        layout.addWidget(mic_group)

        self.populate_devices()

        # Dialog Buttons
        self.button_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.button_box.accepted.connect(self.save_and_accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)

    def populate_devices(self):
        prev_label = self.selected_device['label'] if isinstance(self.selected_device, dict) else None
        prev_toggle_label = (
            self.toggle_selected_device['label']
            if isinstance(self.toggle_selected_device, dict) else None
        )

        self.available_devices = enumerate_input_devices()

        self.device_combo.blockSignals(True)
        self.toggle_device_combo.blockSignals(True)
        self.device_combo.clear()
        self.toggle_device_combo.clear()

        self.device_combo.addItem("Any Device (Auto-detect on press)", None)
        self.toggle_device_combo.addItem("Any Device (Auto-detect on press)", None)

        index_to_select = 0
        toggle_index_to_select = 0

        for dev in self.available_devices:
            self.device_combo.addItem(dev['label'], dev)
            if prev_label and dev['label'] == prev_label:
                index_to_select = self.device_combo.count() - 1

            self.toggle_device_combo.addItem(dev['label'], dev)
            if prev_toggle_label and dev['label'] == prev_toggle_label:
                toggle_index_to_select = self.toggle_device_combo.count() - 1

        self.device_combo.setCurrentIndex(index_to_select)
        self.toggle_device_combo.setCurrentIndex(toggle_index_to_select)
        self.selected_device = self.device_combo.itemData(index_to_select)
        self.toggle_selected_device = self.toggle_device_combo.itemData(toggle_index_to_select)

        self.device_combo.blockSignals(False)
        self.toggle_device_combo.blockSignals(False)

    def refresh_devices_list(self):
        self.devices_list.clear()
        for i, dev in enumerate(self.devices):
            friendly_name = format_trigger_device_name(dev)
            button_label = format_button_label(dev)
            item_text = f"{friendly_name} | Button: {button_label}"
            item = QListWidgetItem(item_text)
            item.setData(Qt.ItemDataRole.UserRole, i)
            self.devices_list.addItem(item)

    def remove_selected_device(self):
        selected_items = self.devices_list.selectedItems()
        if not selected_items:
            return
        indices = sorted(
            (item.data(Qt.ItemDataRole.UserRole) for item in selected_items),
            reverse=True
        )
        for idx in indices:
            if 0 <= idx < len(self.devices):
                del self.devices[idx]
        self.refresh_devices_list()
        self._emit_preview_config()

    def _build_config_dict(self):
        return {
            'devices': copy.deepcopy(self.devices),
            'mic_device': self.mic_combo.currentData(),
            'toggle_trigger': copy.deepcopy(self.toggle_trigger),
        }

    def _emit_preview_config(self, *_args):
        self.preview_config_changed.emit(self._build_config_dict())

    def populate_mics(self):
        self.mic_combo.addItem("Default Source (System Default)", "default")
        
        mics = []
        try:
            # Try to list using pactl first
            res = subprocess.run(['pactl', 'list', 'sources'], capture_output=True, text=True, check=True)
            blocks = res.stdout.split('Source #')
            for block in blocks[1:]:
                lines = block.split('\n')
                name = None
                desc = None
                for line in lines:
                    line = line.strip()
                    if line.startswith('Name: '):
                        name = line[6:]
                    elif line.startswith('Description: '):
                        desc = line[13:]
                if name and not name.endswith('.monitor'):
                    mics.append((name, desc or name))
        except Exception as e:
            print(f"Could not list mic devices using pactl: {e}")
            # Fall back to parsing wpctl status
            try:
                res = subprocess.run(['wpctl', 'status'], capture_output=True, text=True, check=True)
                in_sources = False
                for line in res.stdout.split('\n'):
                    if 'Sources:' in line:
                        in_sources = True
                        continue
                    if in_sources:
                        # Stop if we leave the sources section
                        if not line.strip() or 'Filters:' in line or 'Streams:' in line or 'Video' in line or 'Settings' in line:
                            if line.strip() and not line.startswith(' │'):
                                in_sources = False
                        match = re.search(r'(\d+)\.\s+(.+?)\s*(?:\[|$)', line)
                        if match:
                            source_id = match.group(1)
                            desc = match.group(2).strip()
                            mics.append((source_id, desc))
            except Exception as ex:
                print(f"Could not list mic devices using wpctl: {ex}")

        # Add all discovered mics
        selected_mic = self.current_config.get('mic_device', 'default')
        index_to_select = 0
        
        for name, desc in mics:
            self.mic_combo.addItem(desc, name)
            if name == selected_mic:
                index_to_select = self.mic_combo.count() - 1
                
        self.mic_combo.setCurrentIndex(index_to_select)

    def on_device_changed(self, index):
        if index >= 0:
            self.selected_device = self.device_combo.itemData(index)

    def on_toggle_device_changed(self, index):
        if index >= 0:
            self.toggle_selected_device = self.toggle_device_combo.itemData(index)

    def _format_toggle_text(self):
        if not self.toggle_trigger:
            return "<b>None configured</b>"
        btn_label = format_button_label(self.toggle_trigger)
        dev_label = format_trigger_device_name(self.toggle_trigger)
        return f"<b>{btn_label}</b> (on {dev_label})"

    def _capture_targets_for(self, selected_dev):
        if selected_dev is None:
            # Refresh live list so newly woken/connected devices are included
            self.populate_devices()
            return list(self.available_devices)
        return [selected_dev]

    def toggle_capture(self):
        if self.capture_thread:
            self.reset_capture_ui(emit_finished=True)
            return
        targets = self._capture_targets_for(self.selected_device)
        if not targets:
            QMessageBox.warning(self, "No Devices", "No readable input devices found.")
            return
        self.capture_started.emit()
        self.capture_btn.setText("Press any button... (Cancel)")
        self.capture_mode = 'ptt'
        self.disable_ui_for_capture()
        self.capture_thread = InputCaptureThread(targets)
        self.capture_thread.captured.connect(self.on_captured)
        self.capture_thread.error.connect(self.on_capture_error)
        self.capture_thread.start()

    def start_toggle_capture(self):
        if self.capture_thread:
            self.reset_capture_ui(emit_finished=True)
            return
        targets = self._capture_targets_for(self.toggle_selected_device)
        if not targets:
            QMessageBox.warning(self, "No Devices", "No readable input devices found.")
            return
        self.capture_started.emit()
        self.toggle_capture_btn.setText("Press any button... (Cancel)")
        self.capture_mode = 'toggle'
        self.disable_ui_for_capture()
        self.capture_thread = InputCaptureThread(targets)
        self.capture_thread.captured.connect(self.on_captured)
        self.capture_thread.error.connect(self.on_capture_error)
        self.capture_thread.start()

    def clear_toggle_trigger(self):
        self.toggle_trigger = None
        self.toggle_display_label.setText(self._format_toggle_text())
        self._emit_preview_config()

    def disable_ui_for_capture(self):
        self.capture_btn.setEnabled(False)
        if hasattr(self, 'toggle_capture_btn'):
            self.toggle_capture_btn.setEnabled(False)
        if getattr(self, 'capture_mode', 'ptt') == 'ptt':
            self.capture_btn.setEnabled(True)
        else:
            if hasattr(self, 'toggle_capture_btn'):
                self.toggle_capture_btn.setEnabled(True)
        self.device_combo.setEnabled(False)
        if hasattr(self, 'refresh_btn'):
            self.refresh_btn.setEnabled(False)
        if hasattr(self, 'toggle_device_combo'):
            self.toggle_device_combo.setEnabled(False)
        self.button_box.setEnabled(False)

    def on_captured(self, trigger):
        btn_label = format_button_label(trigger)
        if getattr(self, 'capture_mode', 'ptt') == 'ptt':
            self.last_captured_label = btn_label
            self.code_label.setText(f"<b>{btn_label}</b>")
            new_key = trigger_identity_key(trigger)
            if not any(trigger_identity_key(existing) == new_key for existing in self.devices):
                self.devices.append(trigger)
            self.refresh_devices_list()
        else:
            self.toggle_trigger = trigger
            self.toggle_display_label.setText(self._format_toggle_text())
        self.reset_capture_ui(emit_finished=False)
        self._emit_preview_config()

    def on_capture_error(self, err_msg):
        QMessageBox.warning(self, "Capture Error", f"Failed to capture: {err_msg}")
        self.reset_capture_ui(emit_finished=True)

    def reset_capture_ui(self, emit_finished=False):
        if self.capture_thread:
            self.capture_thread.stop()
            self.capture_thread.wait()
            self.capture_thread = None

        self.capture_btn.setText("Capture Button")
        if hasattr(self, 'toggle_capture_btn'):
            self.toggle_capture_btn.setText("Capture Toggle Button")
            self.toggle_capture_btn.setEnabled(True)
        self.capture_btn.setEnabled(True)
        self.device_combo.setEnabled(True)
        if hasattr(self, 'refresh_btn'):
            self.refresh_btn.setEnabled(True)
        if hasattr(self, 'toggle_device_combo'):
            self.toggle_device_combo.setEnabled(True)
        self.button_box.setEnabled(True)
        if emit_finished:
            self.capture_finished.emit()

    def save_and_accept(self):
        if not self.devices:
            QMessageBox.warning(self, "Incomplete Configuration", "Please add at least one device and capture a button.")
            return
            
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            mic_device = self.mic_combo.currentData()
            config_data = {
                'devices': self.devices,
                'mic_device': mic_device,
                'toggle_trigger': self.toggle_trigger
            }
            with open(CONFIG_FILE, 'w') as f:
                json.dump(config_data, f, indent=4)
                
            self.current_config = config_data
            self.accept()
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Could not save config: {e}")

    def closeEvent(self, event):
        if self.capture_thread:
            self.capture_thread.stop()
            self.capture_thread.wait()
        super().closeEvent(event)


# --- background thread for evdev + direct Triton HID input ---
class InputThread(QThread):
    pressed = pyqtSignal()
    released = pyqtSignal()
    toggle = pyqtSignal()

    def __init__(self, devices_config, toggle_trigger=None):
        super().__init__()
        self.devices_config = devices_config or []
        self.toggle_trigger = toggle_trigger
        self._running = True

    def stop(self):
        self._running = False

    def _normalize_triggers(self):
        evdev_triggers = []
        triton_triggers = []

        def _add(conf, is_toggle, tid):
            if not conf:
                return
            backend = conf.get('backend') or (conf.get('device_match') or {}).get('backend') or 'evdev'
            if backend == 'hidraw_triton':
                triton_triggers.append({
                    'id': tid,
                    'is_toggle': is_toggle,
                    'button_code': conf.get('button_code', 0),
                })
            else:
                evdev_triggers.append({
                    'id': tid,
                    'is_toggle': is_toggle,
                    'device_path': conf.get('device_path'),
                    'device_match': conf.get('device_match'),
                    'event_type': conf.get('event_type', 'key'),
                    'button_code': conf.get('button_code'),
                    'abs_value': conf.get('abs_value'),
                    'abs_threshold': conf.get('abs_threshold', 128),
                })

        tid = 0
        for dev_conf in self.devices_config:
            _add(dev_conf, False, tid)
            tid += 1
        if self.toggle_trigger:
            _add(self.toggle_trigger, True, tid)

        return evdev_triggers, triton_triggers

    def _scan_evdev_metadata(self):
        """Scan evdev.list_devices() once per rescan cycle for metadata matching."""
        class _DevMeta:
            __slots__ = ('info', 'name', 'uniq', 'phys')
            def __init__(self, dev):
                self.info = dev.info
                self.name = dev.name
                self.uniq = dev.uniq or ''
                self.phys = dev.phys or ''

        scanned = []
        for event_path in evdev.list_devices():
            dev = None
            try:
                dev = evdev.InputDevice(event_path)
                scanned.append((event_path, _DevMeta(dev)))
            except OSError:
                continue
            finally:
                if dev is not None:
                    try:
                        dev.close()
                    except Exception:
                        pass
        return scanned

    def run(self):
        evdev_triggers, triton_triggers = self._normalize_triggers()

        evdev_active = {}           # resolved_path -> InputDevice
        evdev_trigger_binding = {}  # trigger_id -> resolved_path
        evdev_pressed = {}          # resolved_path -> set(trigger_id)
        evdev_by_id = {t['id']: t for t in evdev_triggers}

        hidraw_active = {}          # hidraw_path -> fd
        hidraw_state = {}           # fd -> {'path', 'prev_buttons', 'last_report', 'pressed'}

        def _disconnect_evdev(resolved_path, reason=""):
            dev = evdev_active.pop(resolved_path, None)
            held = evdev_pressed.pop(resolved_path, set())
            for tid in held:
                if not evdev_by_id[tid]['is_toggle']:
                    self.released.emit()
            for tid in [k for k, v in evdev_trigger_binding.items() if v == resolved_path]:
                del evdev_trigger_binding[tid]
            if dev is not None:
                try:
                    dev.close()
                except Exception:
                    pass
            if reason:
                print(f"Device disconnected: {resolved_path} ({reason})")

        def _disconnect_hidraw(fd, reason=""):
            st = hidraw_state.pop(fd, None)
            if st:
                hidraw_active.pop(st['path'], None)
                for _ in st['pressed']:
                    self.released.emit()
                if reason:
                    print(f"HID device disconnected: {st['path']} ({reason})")
            try:
                os.close(fd)
            except OSError:
                pass

        next_evdev_scan = 0.0
        next_hidraw_scan = 0.0

        try:
            while self._running:
                now = time.monotonic()

                # 1. Connect/reconnect any unbound evdev triggers (at most once per second)
                unbound_evdev = [t for t in evdev_triggers if t['id'] not in evdev_trigger_binding]
                if unbound_evdev and now >= next_evdev_scan:
                    next_evdev_scan = now + 1.0
                    needs_meta_scan = any(
                        t.get('device_match') and (not t.get('device_path') or not Path(t['device_path']).exists())
                        for t in unbound_evdev
                    )
                    scanned = self._scan_evdev_metadata() if needs_meta_scan else None

                    for trig in unbound_evdev:
                        resolved = resolve_evdev_trigger_path(trig, scanned_devices=scanned)
                        if not resolved:
                            continue
                        if resolved not in evdev_active:
                            try:
                                dev = evdev.InputDevice(resolved)
                                evdev_active[resolved] = dev
                                evdev_pressed[resolved] = set()
                                print(f"Successfully connected/reconnected device: {resolved} ({dev.name})")
                            except OSError:
                                continue
                        evdev_trigger_binding[trig['id']] = resolved

                # 2. Connect/reconnect Triton direct HID nodes (Puck slots / Wired / BLE)
                if triton_triggers and now >= next_hidraw_scan:
                    next_hidraw_scan = now + (2.0 if hidraw_active else 1.0)
                    for node in find_triton_hidraw_nodes():
                        hpath = node['path']
                        if hpath in hidraw_active:
                            continue
                        try:
                            fd = os.open(hpath, os.O_RDONLY | os.O_NONBLOCK)
                        except OSError:
                            continue
                        hidraw_active[hpath] = fd
                        hidraw_state[fd] = {
                            'path': hpath,
                            'prev_buttons': None,
                            'last_report': now,
                            'pressed': set(),
                        }
                        print(f"Connected Steam Controller Direct HID: {hpath}")

                # 3. Release any Triton HID trigger stuck open after wireless sleep/dropout
                any_hidraw_held = False
                for fd, st in list(hidraw_state.items()):
                    if st['pressed']:
                        if (now - st['last_report']) > TRITON_IDLE_RELEASE_TIMEOUT:
                            for _ in st['pressed']:
                                self.released.emit()
                            st['pressed'].clear()
                            st['prev_buttons'] = 0
                        else:
                            any_hidraw_held = True

                evdev_fds = {dev.fd: path for path, dev in evdev_active.items()}
                all_fds = list(hidraw_state.keys()) + list(evdev_fds.keys())

                if not all_fds:
                    self.msleep(500)
                    continue

                timeout = 0.25 if any_hidraw_held else 1.0
                try:
                    ready, _, _ = select.select(all_fds, [], [], timeout)
                except OSError:
                    # Prune any bad/disconnected file descriptors
                    for path, dev in list(evdev_active.items()):
                        try:
                            select.select([dev.fd], [], [], 0)
                        except OSError:
                            _disconnect_evdev(path, "bad fd")
                    for fd in list(hidraw_state.keys()):
                        try:
                            select.select([fd], [], [], 0)
                        except OSError:
                            _disconnect_hidraw(fd, "bad fd")
                    continue

                if not ready:
                    continue

                now = time.monotonic()

                for fd in ready:
                    # --- Handle Triton Direct HID ---
                    if fd in hidraw_state:
                        st = hidraw_state[fd]
                        disconnected = False
                        for _ in range(64):
                            try:
                                data = os.read(fd, 128)
                            except BlockingIOError:
                                break
                            except InterruptedError:
                                continue
                            except OSError as e:
                                _disconnect_hidraw(fd, str(e))
                                disconnected = True
                                break

                            if not data:
                                _disconnect_hidraw(fd, "EOF")
                                disconnected = True
                                break

                            btns = parse_triton_buttons(data)
                            if btns is None:
                                continue

                            st['last_report'] = now
                            prev = st['prev_buttons']
                            if prev is None:
                                # Establish baseline from the first packet so a button still
                                # being released right after Setup capture won't spuriously fire.
                                st['prev_buttons'] = btns
                                continue
                            if btns == prev:
                                continue

                            for trig in triton_triggers:
                                mask = trig['button_code']
                                is_down = bool(btns & mask)
                                was_down = bool(prev & mask)
                                if trig['is_toggle']:
                                    if is_down and not was_down:
                                        self.toggle.emit()
                                else:
                                    tid = trig['id']
                                    if is_down and tid not in st['pressed']:
                                        st['pressed'].add(tid)
                                        self.pressed.emit()
                                    elif not is_down and tid in st['pressed']:
                                        st['pressed'].discard(tid)
                                        self.released.emit()

                            st['prev_buttons'] = btns

                        if disconnected:
                            continue

                    # --- Handle evdev ---
                    elif fd in evdev_fds:
                        path = evdev_fds[fd]
                        device = evdev_active.get(path)
                        if device is None:
                            continue

                        bound_triggers = [
                            evdev_by_id[tid]
                            for tid, bpath in evdev_trigger_binding.items()
                            if bpath == path
                        ]
                        pressed_set = evdev_pressed.get(path)
                        if pressed_set is None:
                            pressed_set = set()
                            evdev_pressed[path] = pressed_set

                        try:
                            events = list(device.read())
                        except BlockingIOError:
                            continue
                        except OSError as e:
                            _disconnect_evdev(path, str(e))
                            continue

                        for event in events:
                            if event.type == evdev.ecodes.EV_KEY:
                                for trig in bound_triggers:
                                    if trig['event_type'] != 'key' or event.code != trig['button_code']:
                                        continue
                                    if trig['is_toggle']:
                                        if event.value == 1:
                                            self.toggle.emit()
                                    else:
                                        tid = trig['id']
                                        if event.value == 1 and tid not in pressed_set:
                                            pressed_set.add(tid)
                                            self.pressed.emit()
                                        elif event.value == 0 and tid in pressed_set:
                                            pressed_set.discard(tid)
                                            self.released.emit()

                            elif event.type == evdev.ecodes.EV_ABS:
                                for trig in bound_triggers:
                                    etype = trig['event_type']
                                    if event.code != trig['button_code']:
                                        continue
                                    if etype == 'abs_hat':
                                        is_down = (event.value == trig['abs_value'])
                                    elif etype == 'abs_trigger':
                                        is_down = (event.value >= trig['abs_threshold'])
                                    else:
                                        continue

                                    tid = trig['id']
                                    was_down = tid in pressed_set
                                    if trig['is_toggle']:
                                        # Track toggle edge using pressed_set to avoid repeat firing
                                        if is_down and not was_down:
                                            pressed_set.add(tid)
                                            self.toggle.emit()
                                        elif not is_down and was_down:
                                            pressed_set.discard(tid)
                                    else:
                                        if is_down and not was_down:
                                            pressed_set.add(tid)
                                            self.pressed.emit()
                                        elif not is_down and was_down:
                                            pressed_set.discard(tid)
                                            self.released.emit()
        finally:
            for path in list(evdev_active.keys()):
                dev = evdev_active.pop(path, None)
                if dev is not None:
                    try:
                        dev.close()
                    except Exception:
                        pass
            for fd in list(hidraw_state.keys()):
                hidraw_state.pop(fd, None)
                try:
                    os.close(fd)
                except OSError:
                    pass


EvdevThread = InputThread


# --- main application ---
class PTTApp:
    def __init__(self, app, config):
        self.app = app
        self.config = config

        self.ptt_enabled = True
        self.is_transmitting = False
        self.pressed_count = 0

        # Pre-render tray icons so press/release doesn't allocate on every transition
        self._icon_cache = {
            'crimson': create_microphone_icon('crimson'),
            'limegreen': create_microphone_icon('limegreen'),
            'dodgerblue': create_microphone_icon('dodgerblue'),
        }

        # Setup Tray Icon
        self.tray_icon = QSystemTrayIcon()
        self.update_icon()
        self.tray_icon.setVisible(True)

        # Build Context Menu
        self.menu = QMenu()
        
        self.toggle_action = QAction("Enable Push-to-Talk")
        self.toggle_action.setCheckable(True)
        self.toggle_action.setChecked(True)
        self.toggle_action.triggered.connect(self.toggle_ptt)
        self.menu.addAction(self.toggle_action)
        
        self.menu.addSeparator()

        self.setup_action = QAction("Setup")
        self.setup_action.triggered.connect(self.open_setup)
        self.menu.addAction(self.setup_action)

        self.menu.addSeparator()

        self.quit_action = QAction("Quit")
        self.quit_action.triggered.connect(self.quit_app)
        self.menu.addAction(self.quit_action)

        self.tray_icon.setContextMenu(self.menu)

        # Start input listener thread
        self.evdev_thread = None
        self.start_evdev_thread()

        # Initialize to muted state
        self.set_mic_mute('1')

        # Allow Python to catch Ctrl+C / Systemd Signals by yielding execution briefly
        self.timer = QTimer()
        self.timer.timeout.connect(lambda: None)
        self.timer.start(500)

        # Create a socket pair to bridge OS signals and Qt's event loop
        self.sig_fd_r, self.sig_fd_w = socket.socketpair()
        self.sig_fd_w.setblocking(False)
        self.sig_fd_r.setblocking(False)

        # Tell Python to write a byte to this socket when ANY signal arrives
        signal.set_wakeup_fd(self.sig_fd_w.fileno())

        # We still need a dummy Python handler so it doesn't ignore the signal entirely
        signal.signal(signal.SIGUSR1, lambda signum, frame: None)

        # Tell Qt to listen to the read end of the socket and wake up instantly
        self.notifier = QSocketNotifier(self.sig_fd_r.fileno(), QSocketNotifier.Type.Read)
        self.notifier.activated.connect(self.handle_signal_wakeup)

    def start_evdev_thread(self):
        devices = self.config.get('devices', [])
        if not devices and 'device_path' in self.config and 'button_code' in self.config:
            devices = [{'device_path': self.config['device_path'], 'button_code': self.config['button_code']}]
            
        if not devices:
            return
            
        toggle_trigger = self.config.get('toggle_trigger', None)
        self.evdev_thread = EvdevThread(devices, toggle_trigger)
        self.evdev_thread.pressed.connect(self.on_press, Qt.ConnectionType.QueuedConnection)
        self.evdev_thread.released.connect(self.on_release, Qt.ConnectionType.QueuedConnection)
        self.evdev_thread.toggle.connect(self.hotkey_toggle_ptt, Qt.ConnectionType.QueuedConnection)
        self.evdev_thread.start()

    def hotkey_toggle_ptt(self):
        self.toggle_action.blockSignals(True)
        self.toggle_action.setChecked(not self.toggle_action.isChecked())
        self.toggle_action.blockSignals(False)
        self.toggle_ptt()

    def stop_evdev_thread(self):
        if self.evdev_thread:
            self.evdev_thread.stop()
            self.evdev_thread.wait()
            self.evdev_thread = None

    def _reset_transmit_state(self):
        if self.pressed_count > 0 or self.is_transmitting:
            self.pressed_count = 0
            self.is_transmitting = False
            if self.ptt_enabled:
                self.set_mic_mute('1')
            self.update_icon()

    def _apply_live_config(self, new_config):
        """Hot-reload the active input listener and mic target without closing Setup."""
        old_mic = self.config.get('mic_device', 'default') if self.config else 'default'
        new_mic = new_config.get('mic_device', 'default') if new_config else 'default'

        self.stop_evdev_thread()
        self._reset_transmit_state()

        if old_mic != new_mic and self.ptt_enabled:
            # Unmute previous mic before switching mute management to the new one
            self.set_mic_mute('0')

        self.config = copy.deepcopy(new_config)

        if old_mic != new_mic and self.ptt_enabled:
            self.set_mic_mute('1')

        devices = self.config.get('devices', [])
        if not devices and 'device_path' in self.config:
            devices = [{'device_path': self.config['device_path'], 'button_code': self.config.get('button_code')}]
        if devices:
            self.start_evdev_thread()

    def open_setup(self):
        if getattr(self, '_setup_open', False):
            return
        self._setup_open = True

        # Check permissions
        try:
            groups = [g.gr_name for g in grp.getgrall() if getpass.getuser() in g.gr_mem]
            current_group = grp.getgrgid(os.getgid()).gr_name
            if 'input' not in groups and current_group != 'input':
                QMessageBox.critical(None, "Permission Denied", 
                    "You must be in the 'input' group to read hardware events.\n\n"
                    "Open a terminal and run:\n"
                    f"sudo usermod -aG input {getpass.getuser()}\n\n"
                    "Then completely log out and log back in to apply the changes.")
        except Exception as e:
            print(f"Failed group check: {e}")

        saved_config = copy.deepcopy(self.config)
        try:
            dialog = SetupDialog(self.config)

            def _pause_for_capture():
                self.stop_evdev_thread()
                self._reset_transmit_state()

            def _resume_after_capture():
                self._apply_live_config(dialog._build_config_dict())

            dialog.capture_started.connect(_pause_for_capture)
            dialog.capture_finished.connect(_resume_after_capture)
            dialog.preview_config_changed.connect(self._apply_live_config)

            if dialog.exec() == QDialog.DialogCode.Accepted:
                self._apply_live_config(dialog.current_config)
                # Enable systemd user service after saving
                try:
                    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=False)
                    res = subprocess.run(['systemctl', '--user', 'enable', '--now', 'plasma-ptt.service'], capture_output=True, text=True)
                    if res.returncode != 0:
                        print(f"Failed to enable systemd service: {res.stderr}")
                except Exception as e:
                    print(f"Exception starting service: {e}")
            else:
                # Revert any live preview changes back to the last saved configuration
                self._apply_live_config(saved_config)
        finally:
            self._setup_open = False

        devices = self.config.get('devices', [])
        if not devices and self.config and 'device_path' in self.config:
            devices = [{'device_path': self.config['device_path']}]

        if not devices:
            print("No devices configured, exiting...")
            self.quit_app()

    def create_icon(self, color_name):
        return create_microphone_icon(color_name)

    def update_icon(self):
        if not self.ptt_enabled:
            self.tray_icon.setIcon(self._icon_cache['dodgerblue'])
            self.tray_icon.setToolTip("Mic Open (PTT Disabled)")
        elif self.is_transmitting:
            self.tray_icon.setIcon(self._icon_cache['limegreen'])
            self.tray_icon.setToolTip("Transmitting")
        else:
            self.tray_icon.setIcon(self._icon_cache['crimson'])
            self.tray_icon.setToolTip("Muted (PTT Ready)")

    def set_mic_mute(self, state):
        mic_device = self.config.get('mic_device', 'default')
        if not mic_device or mic_device == 'default':
            subprocess.Popen(
                ['wpctl', 'set-mute', '@DEFAULT_AUDIO_SOURCE@', state],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
        else:
            if mic_device.isdigit():
                subprocess.Popen(
                    ['wpctl', 'set-mute', mic_device, state],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
            else:
                subprocess.Popen(
                    ['pactl', 'set-source-mute', mic_device, state],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )

    def _get_sound_path(self, filename):
        """Helper to find custom sound or fallback to system installed sound."""
        user_sound = CONFIG_DIR / 'sounds' / filename
        system_sound = Path('/usr/share/plasma-ptt/sounds') / filename
        if user_sound.exists():
            return user_sound
        elif system_sound.exists():
            return system_sound
        return None

    def play_toggle_sound(self, ptt_is_active):
        """Plays the custom ascending/descending toggle sounds."""
        filename = 'ptt_enabled.wav' if ptt_is_active else 'ptt_disabled.wav'
        sound_to_play = self._get_sound_path(filename)
            
        if sound_to_play:
            subprocess.Popen(
                ['pw-play', str(sound_to_play)], 
                stdout=subprocess.DEVNULL, 
                stderr=subprocess.DEVNULL
            )
        else:
            print(f"Warning: Could not find toggle sound {filename}")

    def play_ptt_chirp(self, is_opening):
        """Plays a short, custom walkie-talkie chirp from the config folder."""
        filename = 'ptt_open.wav' if is_opening else 'ptt_close.wav'
        sound_file = self._get_sound_path(filename)

        if sound_file:
            subprocess.Popen(
                ['pw-play', str(sound_file)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )

    def toggle_ptt(self):
        self.ptt_enabled = self.toggle_action.isChecked()
        if not self.ptt_enabled:
            # Reset press tracking so a held button doesn't orphan the count.
            self.pressed_count = 0
            self.is_transmitting = False
            self.set_mic_mute('0') # Unmute
        else:
            self.set_mic_mute('1') # Mute

        self.update_icon()
        self.play_toggle_sound(self.ptt_enabled)

    def handle_signal_wakeup(self, fd):
        """Triggered by the socket when a UNIX signal hits."""
        # Read the byte to clear the socket buffer
        try:
            self.sig_fd_r.recv(1)
        except BlockingIOError:
            pass
        
        # Now we are guaranteed to be awake and inside the active Qt event loop!
        current_state = self.toggle_action.isChecked()
        self.toggle_action.setChecked(not current_state)
        self.toggle_ptt()

    def on_press(self):
        if self.ptt_enabled:
            if self.pressed_count == 0:
                self.set_mic_mute('0')
                self.is_transmitting = True
                self.update_icon()
                self.play_ptt_chirp(True)
            self.pressed_count += 1

    def on_release(self):
        if self.ptt_enabled:
            self.pressed_count = max(0, self.pressed_count - 1)
            if self.pressed_count == 0:
                self.set_mic_mute('1')
                self.is_transmitting = False
                self.update_icon()
                self.play_ptt_chirp(False)

    def quit_app(self):
        print("Cleaning up and exiting...")
        self.set_mic_mute('0') # Unmute on exit
        self.stop_evdev_thread()
        self.app.quit()


if __name__ == '__main__':
    # Handle termination signals cleanly
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    config = load_config()
    
    setup_requested = (len(sys.argv) > 1 and sys.argv[1] == '--setup')
    
    def has_configured_device(cfg):
        if not cfg: return False
        devs = cfg.get('devices', [])
        if not devs and 'device_path' in cfg:
            devs = [{'device_path': cfg['device_path']}]
        return len(devs) > 0

    needs_setup = not config or not has_configured_device(config)

    if setup_requested or needs_setup:
        # Check permissions
        try:
            groups = [g.gr_name for g in grp.getgrall() if getpass.getuser() in g.gr_mem]
            current_group = grp.getgrgid(os.getgid()).gr_name
            if 'input' not in groups and current_group != 'input':
                QMessageBox.critical(None, "Permission Denied", 
                    "You must be in the 'input' group to read hardware events.\n\n"
                    "Open a terminal and run:\n"
                    f"sudo usermod -aG input {getpass.getuser()}\n\n"
                    "Then completely log out and log back in to apply the changes.")
        except Exception as e:
            print(f"Failed group check: {e}")

        dialog = SetupDialog(config)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            config = dialog.current_config
            # Enable systemd user service after saving
            try:
                subprocess.run(['systemctl', '--user', 'daemon-reload'], check=False)
                res = subprocess.run(['systemctl', '--user', 'enable', '--now', 'plasma-ptt.service'], capture_output=True, text=True)
                if res.returncode != 0:
                    print(f"Failed to enable systemd service: {res.stderr}")
            except Exception as e:
                print(f"Exception starting service: {e}")

            if setup_requested:
                sys.exit(0)
        else:
            if needs_setup:
                print("Setup cancelled and no valid config exists. Exiting.")
                sys.exit(0)
            if setup_requested:
                sys.exit(0)

    if not config or not has_configured_device(config):
        sys.exit(1)

    ptt_app = PTTApp(app, config)
    sys.exit(app.exec())
