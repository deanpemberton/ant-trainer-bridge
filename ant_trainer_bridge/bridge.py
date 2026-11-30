#!/usr/bin/env python3
import json
import logging
import os
import signal
import sys
import threading
import time
import http.client
from collections import deque
from pathlib import Path

import paho.mqtt.client as mqtt

OPTIONS_PATH = Path(os.environ.get("ANT_OPTIONS_PATH", "/data/options.json"))
LOG = logging.getLogger("ant-trainer-bridge")
APP_UID = 10001
APP_GID = 10001


def drop_privileges():
    """Permanently drop root after the ANT USB handle has been claimed."""
    if os.geteuid() != 0:
        return
    os.setgroups([])
    os.setgid(APP_GID)
    os.setuid(APP_UID)
    LOG.info("Dropped privileges to uid=%s gid=%s", APP_UID, APP_GID)


def open_ant_node(node_factory):
    """Open/claim the ANT USB device with privilege, then immediately drop it."""
    node = node_factory()
    drop_privileges()
    return node


def dispose_usb_resources(dev):
    """Release libusb resources without trying to reattach a kernel driver."""
    import usb.util
    usb.util.dispose_resources(dev)


def stop_ant_node(node):
    """Stop OpenANT cleanly after privileges have already been dropped.

    OpenANT 1.3.4 unconditionally calls attach_kernel_driver() from the USB
    driver's close() method. That operation needs privilege on HAOS and fails
    after the bridge has permanently dropped to UID/GID 10001. On process
    shutdown we only need to release libusb resources; the host kernel will
    reprobe/rebind the device as appropriate.
    """
    driver = getattr(getattr(node, "ant", None), "_driver", None)
    dev = getattr(driver, "dev", None)

    if driver is not None:
        if dev is not None:
            dispose_usb_resources(dev)
        driver.close = lambda: None

    node.stop()



# Deliberately slow simulation profile for dashboard and automation testing.
# Power values are chosen to traverse Z1-Z6 for the current 215 W cycling FTP.
SIMULATION_STEPS = [
    {"label": "Idle", "power": 0, "cadence": 0, "heart_rate": 82, "resistance": 0, "duration": 10},
    {"label": "Z1 Recovery", "power": 95, "cadence": 78, "heart_rate": 98, "resistance": 18, "duration": 30},
    {"label": "Z2 Endurance", "power": 140, "cadence": 84, "heart_rate": 112, "resistance": 28, "duration": 30},
    {"label": "Z3 Tempo", "power": 180, "cadence": 88, "heart_rate": 126, "resistance": 38, "duration": 30},
    {"label": "Z4 Threshold", "power": 215, "cadence": 92, "heart_rate": 142, "resistance": 48, "duration": 35},
    {"label": "Z5 VO2", "power": 245, "cadence": 96, "heart_rate": 156, "resistance": 58, "duration": 30},
    {"label": "Z6 Anaerobic", "power": 285, "cadence": 100, "heart_rate": 170, "resistance": 70, "duration": 25},
    {"label": "Z5 VO2", "power": 245, "cadence": 96, "heart_rate": 160, "resistance": 58, "duration": 25},
    {"label": "Z4 Threshold", "power": 215, "cadence": 92, "heart_rate": 150, "resistance": 48, "duration": 25},
    {"label": "Z3 Tempo", "power": 180, "cadence": 88, "heart_rate": 138, "resistance": 38, "duration": 25},
    {"label": "Z2 Endurance", "power": 140, "cadence": 84, "heart_rate": 122, "resistance": 28, "duration": 25},
    {"label": "Z1 Recovery", "power": 95, "cadence": 78, "heart_rate": 105, "resistance": 18, "duration": 30},
    {"label": "Idle", "power": 0, "cadence": 0, "heart_rate": 88, "resistance": 0, "duration": 10},
]


def load_options():
    defaults = {
        "simulation": True,
        "capture_all": False,
        "mqtt_base_topic": "home/trainer",
        "ant_device_id": 0,
        "hr_device_id": 0,
        "active_power_threshold": 20,
        "active_timeout_seconds": 15,
        "packet_stale_seconds": 5,
    }
    if OPTIONS_PATH.exists():
        defaults.update(json.loads(OPTIONS_PATH.read_text()))
    return defaults


def supervisor_mqtt_service():
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return None

    connection = http.client.HTTPConnection("supervisor", timeout=5)
    try:
        connection.request(
            "GET",
            "/services/mqtt",
            headers={"Authorization": f"Bearer {token}"},
        )
        response = connection.getresponse()
        if response.status != 200:
            LOG.warning("Supervisor MQTT service returned HTTP %s", response.status)
            return None
        payload = json.load(response)
        if payload.get("result") == "ok":
            return payload.get("data")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        LOG.warning("Unable to read Supervisor MQTT service: %s", exc)
    finally:
        connection.close()
    return None


def resolve_mqtt(options):
    service = supervisor_mqtt_service()
    if not service:
        raise RuntimeError(
            "Home Assistant Supervisor MQTT service is required; "
            "manual broker credentials are intentionally unsupported"
        )

    LOG.info("Using MQTT service supplied by Home Assistant Supervisor")
    return {
        "host": service["host"],
        "port": int(service["port"]),
        "username": service.get("username", ""),
        "password": service.get("password", ""),
        "ssl": bool(service.get("ssl", False)),
    }



# Continuous RX scan mode sees all ANT+ profiles without allocating a
# dedicated ANT channel per device. Keep discovery separate from the
# configured primary trainer/HR streams used by existing dashboards.
SCAN_PROFILES = {11: "Bicycle power", 17: "Fitness equipment", 120: "Heart rate",
                 121: "Speed and cadence", 122: "Cadence", 123: "Speed",
                 124: "Stride speed", 40: "Radar", 34: "Shifting"}
SCAN_METRICS = {
    "power": ("Power", "W", "power"),
    "cadence": ("Cadence", "rpm", None),
    "right_balance": ("Right power balance", "%", None),
    "resistance": ("Resistance", "%", None),
    "speed": ("Speed", "km/h", "speed"),
    "heart_rate": ("Heart rate", "bpm", None),
    "battery": ("Battery", "%", "battery"),
    "packets": ("Received packets", None, None),
    "manufacturer_id": ("Manufacturer ID", None, None),
    "model_number": ("Model number", None, None),
    "serial_number": ("Serial number", None, None),
}


def scan_fields(profile, data):
    """Decode only known broadcast fields; unknown pages remain raw."""
    page = data[0]
    fields = {}
    if profile == 11 and page == 0x10:
        power = data[6] | (data[7] << 8)
        if power != 0xFFFF:
            fields["power"] = power
        if data[3] != 0xFF:
            fields["cadence"] = data[3]
        if data[2] & 0x80 and (data[2] & 0x7F) <= 100:
            fields["right_balance"] = data[2] & 0x7F
    elif profile == 17:
        if page == 0x19:
            power = data[5] | ((data[6] & 0x0F) << 8)
            if power != 0xFFF:
                fields["power"] = power
            if data[2] != 0xFF:
                fields["cadence"] = data[2]
        elif page == 0x10:
            speed = data[4] | (data[5] << 8)
            if speed != 0xFFFF:
                fields["speed"] = round(speed * 0.0036, 1)
        elif page == 0x11 and data[6] <= 200:
            fields["resistance"] = data[6] / 2
    elif profile == 120 and (page & 0x7F) <= 7:
        if 20 <= data[7] <= 250:
            fields["heart_rate"] = data[7]
        if (page & 0x7F) == 7 and data[1] <= 100:
            fields["battery"] = data[1]
    if page == 80:
        manufacturer = data[4] | (data[5] << 8)
        model = data[6] | (data[7] << 8)
        if manufacturer != 0xFFFF:
            fields["manufacturer_id"] = manufacturer
        if model != 0xFFFF:
            fields["model_number"] = model
    elif page == 81:
        serial = int.from_bytes(bytes(data[4:8]), "little")
        if serial != 0xFFFFFFFF:
            fields["serial_number"] = serial
    return fields


class ScanCapture:
    """Publish every received extended packet and independent device states."""
    def __init__(self, bridge):
        self.bridge = bridge
        self.lock = threading.Lock()
        self.devices = {}
        self.primary_trainer = int(bridge.o["ant_device_id"])
        self.primary_hr = int(bridge.o["hr_device_id"])
        self.stale = max(1, int(bridge.o["packet_stale_seconds"]))

    def _prefix(self, key):
        return f"{self.bridge.base}/devices/{key}"

    def _discover(self, key, info, fields):
        prefix = self._prefix(key)
        identity = f"ant_trainer_bridge_scan_{key}"
        for metric in fields:
            name, unit, device_class = SCAN_METRICS[metric]
            config = {
                "name": name,
                "unique_id": f"{identity}_{metric}",
                "state_topic": f"{prefix}/state",
                "value_template": "{{ value_json." + metric + " | default(none) }}",
                "availability_topic": f"{self.bridge.base}/availability",
                "expire_after": max(10, self.stale * 2),
                "device": {"identifiers": [identity],
                           "name": f"ANT+ {info['profile_name']} {info['device_id']} ({info['transmission_type']})",
                           "manufacturer": "ANT+", "via_device": "ant_trainer_bridge"},
            }
            if unit:
                config["unit_of_measurement"] = unit
                config["state_class"] = "measurement"
            if device_class:
                config["device_class"] = device_class
            if not unit:
                config["entity_category"] = "diagnostic"
            self.bridge.mqtt.publish(
                f"homeassistant/sensor/{identity}/{metric}/config",
                json.dumps(config), retain=True)

    def republish_discovery(self):
        with self.lock:
            for key, info in self.devices.items():
                self._discover(key, info, info["values"])

    def on_packet(self, data):
        # Extended channel-ID flag and four identity bytes are mandatory.
        if len(data) < 13 or not (data[8] & 0x80):
            return
        number = data[9] | (data[10] << 8)
        profile = data[11] & 0x7F
        trans = data[12]
        key = f"{profile}_{number}_{trans}"
        now = time.monotonic()
        fields = scan_fields(profile, data[:8])
        raw = {"device_id": number, "device_type": profile,
               "transmission_type": trans, "timestamp": time.time(),
               "page": data[0], "payload": bytes(data[:8]).hex()}
        # Bound discovery state in a busy RF environment. Raw messages are
        # still published even when no more device entities can be allocated.
        self.bridge.mqtt.publish(f"{self._prefix(key)}/raw",
                                 json.dumps(raw), retain=False)
        with self.lock:
            if key not in self.devices:
                if len(self.devices) >= 128:
                    return
                self.devices[key] = {
                    "device_id": number, "device_type": profile,
                    "transmission_type": trans,
                    "profile_name": SCAN_PROFILES.get(profile, f"Profile {profile}"),
                    "values": {}, "last_seen": now, "packets": 0,
                }
                LOG.info("Discovered ANT+ device %s: %s", key,
                         self.devices[key]["profile_name"])
            info = self.devices[key]
            info["last_seen"] = now
            info["packets"] += 1
            fields["packets"] = info["packets"]
            new = set(fields) - set(info["values"])
            info["values"].update({k: (v, now) for k, v in fields.items()})
            if new:
                self._discover(key, info, sorted(new))
            if profile == 17 and not self.primary_trainer:
                self.primary_trainer = number
            if profile == 120 and not self.primary_hr:
                self.primary_hr = number
        # Never mix pedal power into the existing primary trainer state.
        if profile == 17 and number == self.primary_trainer:
            self.bridge.update(power=fields.get("power"),
                               cadence=fields.get("cadence"),
                               speed=(fields["speed"] / 3.6 if "speed" in fields else None),
                               resistance=fields.get("resistance"),
                               ant_device_id=number, trainer_packet=True)
        elif profile == 120 and number == self.primary_hr:
            self.bridge.update(heart_rate=fields.get("heart_rate"),
                               hr_device_id=number, hr_packet=True)

    def publish_states(self):
        now = time.monotonic()
        with self.lock:
            for key, info in self.devices.items():
                if now - info["last_seen"] > self.stale:
                    # No state refresh; HA expire_after marks sleeping devices
                    # unavailable without falsely claiming the bridge is offline.
                    continue
                state = {k: v if (k in ("packets", "manufacturer_id", "model_number",
                                         "serial_number", "battery") or now - ts <= self.stale)
                         else None for k, (v, ts) in info["values"].items()}
                self.bridge.mqtt.publish(f"{self._prefix(key)}/state",
                                         json.dumps(state), retain=False)


class Bridge:
    def __init__(self, options):
        self.o = options
        self.base = self.o["mqtt_base_topic"].rstrip("/")
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.scan = None

        self.last_active = 0.0
        self.last_trainer_packet = None
        self.last_hr_packet = None
        self.session_started = None
        self.session_power_sum = 0.0
        self.session_power_count = 0
        self.session_power_max = 0
        self.session_hr_sum = 0.0
        self.session_hr_count = 0
        self.session_hr_max = 0
        self.power_samples = deque()

        self.latest = {
            "power": 0,
            "power_3s": 0,
            "power_10s": 0,
            "power_30s": 0,
            "cadence": 0,
            "resistance": None,
            "speed": None,
            "heart_rate": None,
            "active": False,
            "session_elapsed": 0,
            "session_avg_power": 0,
            "session_max_power": 0,
            "session_avg_hr": 0,
            "session_max_hr": 0,
            "trainer_packet_age": None,
            "hr_packet_age": None,
            "trainer_signal_ok": False,
            "hr_signal_ok": False,
            "ant_device_id": None,
            "hr_device_id": None,
            "source": "simulation" if self.o["simulation"] else "ant",
        }

        self.mqtt_config = resolve_mqtt(options)
        self.mqtt = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id="ant-trainer-bridge",
        )
        if self.mqtt_config["username"]:
            self.mqtt.username_pw_set(
                self.mqtt_config["username"],
                self.mqtt_config["password"],
            )
        if self.mqtt_config["ssl"]:
            self.mqtt.tls_set()
        self.mqtt.will_set(f"{self.base}/availability", "offline", retain=True)
        self.mqtt.on_connect = self.on_mqtt_connect

    def on_mqtt_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code == 0 and not self.stop.is_set():
            self.mqtt.publish(f"{self.base}/availability", "online", retain=True)
            self.publish_discovery()
            if self.scan is not None:
                self.scan.republish_discovery()
            self.publish_state()

    def connect(self):
        LOG.info(
            "Connecting to MQTT at %s:%s",
            self.mqtt_config["host"],
            self.mqtt_config["port"],
        )
        self.mqtt.connect(
            self.mqtt_config["host"],
            self.mqtt_config["port"],
            60,
        )
        self.mqtt.loop_start()
        self.mqtt.publish(f"{self.base}/availability", "online", retain=True)
        self.publish_discovery()
        self.publish_state()

    def publish_discovery(self):
        device = {
            "identifiers": ["ant_trainer_bridge"],
            "name": "ANT+ Training Telemetry",
            "manufacturer": "ANT+",
            "model": "FE-C + HR Bridge",
            "sw_version": "0.3.9",
        }
        availability = [{"topic": f"{self.base}/availability"}]
        entities = {
            "power": {"component":"sensor","name":"Trainer Power","device_class":"power","unit_of_measurement":"W","state_class":"measurement","value_template":"{{ value_json.power }}"},
            "power_3s": {"component":"sensor","name":"Power 3s","device_class":"power","unit_of_measurement":"W","state_class":"measurement","value_template":"{{ value_json.power_3s }}"},
            "power_10s": {"component":"sensor","name":"Power 10s","device_class":"power","unit_of_measurement":"W","state_class":"measurement","value_template":"{{ value_json.power_10s }}"},
            "power_30s": {"component":"sensor","name":"Power 30s","device_class":"power","unit_of_measurement":"W","state_class":"measurement","value_template":"{{ value_json.power_30s }}"},
            "cadence": {"component":"sensor","name":"Trainer Cadence","unit_of_measurement":"rpm","state_class":"measurement","icon":"mdi:rotate-360","value_template":"{{ value_json.cadence }}"},
            "resistance": {"component":"sensor","name":"Trainer Resistance","unit_of_measurement":"%","state_class":"measurement","icon":"mdi:gauge","value_template":"{{ value_json.resistance if value_json.resistance is not none else 0 }}"},
            "speed": {"component":"sensor","name":"Trainer Speed","unit_of_measurement":"km/h","state_class":"measurement","device_class":"speed","value_template":"{{ value_json.speed if value_json.speed is not none else 0 }}"},
            "heart_rate": {"component":"sensor","name":"Heart Rate","unit_of_measurement":"bpm","state_class":"measurement","icon":"mdi:heart-pulse","value_template":"{{ value_json.heart_rate if value_json.heart_rate is not none else 0 }}"},
            "active": {"component":"binary_sensor","name":"Trainer Active","device_class":"running","value_template":"{{ 'ON' if value_json.active else 'OFF' }}","payload_on":"ON","payload_off":"OFF"},
            "session_elapsed": {"component":"sensor","name":"Session Elapsed","device_class":"duration","unit_of_measurement":"s","state_class":"measurement","value_template":"{{ value_json.session_elapsed }}"},
            "session_avg_power": {"component":"sensor","name":"Session Average Power","device_class":"power","unit_of_measurement":"W","state_class":"measurement","value_template":"{{ value_json.session_avg_power }}"},
            "session_max_power": {"component":"sensor","name":"Session Max Power","device_class":"power","unit_of_measurement":"W","state_class":"measurement","value_template":"{{ value_json.session_max_power }}"},
            "session_avg_hr": {"component":"sensor","name":"Session Average Heart Rate","unit_of_measurement":"bpm","state_class":"measurement","icon":"mdi:heart-pulse","value_template":"{{ value_json.session_avg_hr }}"},
            "session_max_hr": {"component":"sensor","name":"Session Max Heart Rate","unit_of_measurement":"bpm","state_class":"measurement","icon":"mdi:heart-pulse","value_template":"{{ value_json.session_max_hr }}"},
            "trainer_packet_age": {"component":"sensor","name":"Trainer Packet Age","device_class":"duration","unit_of_measurement":"s","state_class":"measurement","entity_category":"diagnostic","value_template":"{{ value_json.trainer_packet_age if value_json.trainer_packet_age is not none else 999 }}"},
            "hr_packet_age": {"component":"sensor","name":"HR Packet Age","device_class":"duration","unit_of_measurement":"s","state_class":"measurement","entity_category":"diagnostic","value_template":"{{ value_json.hr_packet_age if value_json.hr_packet_age is not none else 999 }}"},
            "trainer_signal_ok": {"component":"binary_sensor","name":"Trainer Signal","device_class":"connectivity","entity_category":"diagnostic","value_template":"{{ 'ON' if value_json.trainer_signal_ok else 'OFF' }}","payload_on":"ON","payload_off":"OFF"},
            "hr_signal_ok": {"component":"binary_sensor","name":"HR Signal","device_class":"connectivity","entity_category":"diagnostic","value_template":"{{ 'ON' if value_json.hr_signal_ok else 'OFF' }}","payload_on":"ON","payload_off":"OFF"},
            "ant_device_id": {"component":"sensor","name":"Trainer ANT Device ID","icon":"mdi:identifier","value_template":"{{ value_json.ant_device_id if value_json.ant_device_id is not none else 'unknown' }}","entity_category":"diagnostic"},
            "hr_device_id": {"component":"sensor","name":"HR ANT Device ID","icon":"mdi:identifier","value_template":"{{ value_json.hr_device_id if value_json.hr_device_id is not none else 'unknown' }}","entity_category":"diagnostic"},
            "source": {"component":"sensor","name":"Bridge Source","icon":"mdi:source-branch","value_template":"{{ value_json.source }}","entity_category":"diagnostic"},
        }
        for object_id, config in entities.items():
            config = dict(config)
            component = config.pop("component")
            payload = {
                **config,
                "unique_id": f"ant_trainer_bridge_{object_id}",
                "state_topic": f"{self.base}/state",
                "availability": availability,
                "device": device,
            }
            topic = f"homeassistant/{component}/ant_trainer_bridge/{object_id}/config"
            self.mqtt.publish(topic, json.dumps(payload), retain=True)

    def _window_average(self, seconds, now):
        values = [value for ts, value in self.power_samples if now - ts <= seconds]
        return int(round(sum(values) / len(values))) if values else 0

    def _reset_session(self, now):
        self.session_started = now
        self.session_power_sum = 0.0
        self.session_power_count = 0
        self.session_power_max = 0
        self.session_hr_sum = 0.0
        self.session_hr_count = 0
        self.session_hr_max = 0

    def _refresh_derived(self, now):
        while self.power_samples and now - self.power_samples[0][0] > 30:
            self.power_samples.popleft()

        active = (now - self.last_active) <= int(self.o["active_timeout_seconds"])
        if active and self.session_started is None:
            self._reset_session(now)
        elif not active and self.session_started is not None:
            self.session_started = None

        self.latest["active"] = active
        self.latest["power_3s"] = self._window_average(3, now)
        self.latest["power_10s"] = self._window_average(10, now)
        self.latest["power_30s"] = self._window_average(30, now)
        self.latest["session_elapsed"] = (
            int(now - self.session_started) if self.session_started is not None else 0
        )
        self.latest["session_avg_power"] = (
            int(round(self.session_power_sum / self.session_power_count))
            if self.session_power_count else 0
        )
        self.latest["session_max_power"] = self.session_power_max
        self.latest["session_avg_hr"] = (
            int(round(self.session_hr_sum / self.session_hr_count))
            if self.session_hr_count else 0
        )
        self.latest["session_max_hr"] = self.session_hr_max

        stale = float(self.o["packet_stale_seconds"])

        trainer_age = (
            now - self.last_trainer_packet
            if self.last_trainer_packet is not None else None
        )
        hr_age = (
            now - self.last_hr_packet
            if self.last_hr_packet is not None else None
        )

        self.latest["trainer_signal_ok"] = (
            trainer_age is not None and trainer_age <= stale
        )
        self.latest["hr_signal_ok"] = (
            hr_age is not None and hr_age <= stale
        )

        # Avoid recorder churn while signals are healthy. Packet age only
        # becomes interesting once a stream is stale, at which point publish
        # whole seconds rather than sub-second jitter.
        self.latest["trainer_packet_age"] = (
            0 if self.latest["trainer_signal_ok"]
            else int(trainer_age) if trainer_age is not None else None
        )
        self.latest["hr_packet_age"] = (
            0 if self.latest["hr_signal_ok"]
            else int(hr_age) if hr_age is not None else None
        )

    def publish_state(self):
        with self.lock:
            now = time.monotonic()
            self._refresh_derived(now)
            payload = json.dumps(self.latest, separators=(",", ":"))
        self.mqtt.publish(f"{self.base}/state", payload, retain=False)

    def status_loop(self):
        heartbeat = 0
        while not self.stop.wait(1):
            self.publish_state()
            if self.scan is not None:
                self.scan.publish_states()
            heartbeat += 1
            if heartbeat >= 30:
                heartbeat = 0
                if self.mqtt.is_connected():
                    self.mqtt.publish(f"{self.base}/availability", "online", retain=True)

    def update(self, power=None, cadence=None, resistance=None, speed=None, heart_rate=None,
               ant_device_id=None, hr_device_id=None, trainer_packet=False,
               hr_packet=False):
        with self.lock:
            now = time.monotonic()

            if trainer_packet:
                self.last_trainer_packet = now
            if hr_packet:
                self.last_hr_packet = now

            if power is not None:
                try:
                    power = max(0, int(round(float(power))))
                    self.latest["power"] = power
                    self.power_samples.append((now, power))
                    if power >= int(self.o["active_power_threshold"]):
                        if (now - self.last_active) > int(self.o["active_timeout_seconds"]):
                            self._reset_session(now)
                        self.last_active = now
                    if self.session_started is not None or power >= int(self.o["active_power_threshold"]):
                        self.session_power_sum += power
                        self.session_power_count += 1
                        self.session_power_max = max(self.session_power_max, power)
                except (TypeError, ValueError):
                    pass

            if cadence is not None:
                try:
                    cadence = int(round(float(cadence)))
                    if 0 <= cadence < 255:
                        self.latest["cadence"] = cadence
                except (TypeError, ValueError):
                    pass

            if resistance is not None:
                try:
                    resistance = float(resistance)
                    if 0 <= resistance <= 100:
                        self.latest["resistance"] = round(resistance, 1)
                except (TypeError, ValueError):
                    pass

            if speed is not None:
                try:
                    speed = float(speed)
                    if 0 <= speed < 65.535:
                        self.latest["speed"] = round(speed * 3.6, 1)
                except (TypeError, ValueError):
                    pass

            if heart_rate is not None:
                try:
                    heart_rate = int(round(float(heart_rate)))
                    if 20 <= heart_rate <= 250:
                        self.latest["heart_rate"] = heart_rate
                        if self.session_started is not None:
                            self.session_hr_sum += heart_rate
                            self.session_hr_count += 1
                            self.session_hr_max = max(self.session_hr_max, heart_rate)
                except (TypeError, ValueError):
                    pass

            if ant_device_id is not None:
                self.latest["ant_device_id"] = ant_device_id
            if hr_device_id is not None:
                self.latest["hr_device_id"] = hr_device_id

            self._refresh_derived(now)
            payload = json.dumps(self.latest, separators=(",", ":"))

        self.mqtt.publish(f"{self.base}/state", payload, retain=False)

    def run_simulation(self):
        LOG.info("Simulation mode enabled")
        self.latest["ant_device_id"] = 99999
        self.latest["hr_device_id"] = 88888

        while not self.stop.is_set():
            for step in SIMULATION_STEPS:
                LOG.info(
                    "SIM entering %s for %ss: power=%s W cadence=%s rpm hr=%s bpm resistance=%s%%",
                    step["label"],
                    step["duration"],
                    step["power"],
                    step["cadence"],
                    step["heart_rate"],
                    step["resistance"],
                )
                for _ in range(step["duration"]):
                    if self.stop.is_set():
                        return
                    self.update(
                        power=step["power"],
                        cadence=step["cadence"],
                        heart_rate=step["heart_rate"],
                        resistance=step["resistance"],
                        trainer_packet=True,
                        hr_packet=True,
                    )
                    self.stop.wait(1)

    def run_scan(self):
        from openant.easy.node import Node
        from openant.easy.channel import Channel
        from openant.devices import ANTPLUS_NETWORK_KEY

        node = open_ant_node(Node)
        channel = None
        try:
            node.set_network_key(0x00, ANTPLUS_NETWORK_KEY)
            self.scan = ScanCapture(self)
            channel = node.new_channel(Channel.Type.UNIDIRECTIONAL_RECEIVE_ONLY, 0, 0)
            channel.on_broadcast_data = self.scan.on_packet
            channel.on_burst_data = self.scan.on_packet
            channel.on_acknowledge_data = self.scan.on_packet
            channel.set_id(0, 0, 0)
            channel.set_period(0)
            channel.set_rf_freq(57)
            channel.enable_extended_messages(1)
            channel.open_rx_scan_mode()
            LOG.info("Continuous receive-only ANT+ capture enabled")
            self.connect()
            threading.Thread(target=self.status_loop, name="status-publisher",
                             daemon=True).start()
            node.start()
        finally:
            try:
                if channel is not None:
                    channel.close()
            finally:
                stop_ant_node(node)

    def run_ant(self):
        if self.o.get("capture_all", False):
            self.run_scan()
            return
        from openant.easy.node import Node
        from openant.devices import ANTPLUS_NETWORK_KEY
        from openant.devices.fitness_equipment import FitnessEquipment
        from openant.devices.heart_rate import HeartRate, HeartRateData

        LOG.info(
            "Starting passive ANT+ listeners; trainer id=%s hr id=%s",
            self.o["ant_device_id"],
            self.o["hr_device_id"],
        )
        node = open_ant_node(Node)
        node.set_network_key(0x00, ANTPLUS_NETWORK_KEY)
        trainer = FitnessEquipment(node, device_id=int(self.o["ant_device_id"]))
        hr = HeartRate(node, device_id=int(self.o["hr_device_id"]))

        # Root was needed only to claim/detach the USB device. From this point
        # onward the process is permanently unprivileged.
        self.connect()
        threading.Thread(
            target=self.status_loop,
            name="status-publisher",
            daemon=True,
        ).start()

        def on_trainer_found():
            LOG.info("ANT+ fitness equipment found: device_id=%s", trainer.device_id)
            self.update(ant_device_id=trainer.device_id, trainer_packet=True)

        def on_trainer_data(page, page_name, data):
            try:
                fields = data.to_influx_json({}).get("fields", {})
                self.update(
                    power=fields.get("instantaneous_power"),
                    cadence=fields.get("cadence"),
                    resistance=fields.get("resistance", fields.get("resistence")),
                    speed=fields.get("speed"),
                    ant_device_id=trainer.device_id,
                    trainer_packet=True,
                )
            except Exception:
                LOG.exception(
                    "Failed to decode FE-C data page %s (%s)",
                    page, page_name,
                )

        def on_hr_found():
            LOG.info("ANT+ heart-rate monitor found: device_id=%s", hr.device_id)
            self.update(hr_device_id=hr.device_id, hr_packet=True)

        def on_hr_data(page, page_name, data):
            if isinstance(data, HeartRateData):
                self.update(
                    heart_rate=data.heart_rate,
                    hr_device_id=hr.device_id,
                    hr_packet=True,
                )

        trainer.on_found = on_trainer_found
        trainer.on_device_data = on_trainer_data
        hr.on_found = on_hr_found
        hr.on_device_data = on_hr_data

        try:
            node.start()
        finally:
            for device in (trainer, hr):
                try:
                    device.close_channel()
                except Exception:
                    LOG.exception("Error closing ANT+ channel")
            stop_ant_node(node)

    def close(self):
        self.stop.set()
        try:
            self.mqtt.publish(f"{self.base}/availability", "offline", retain=True)
            self.mqtt.disconnect()
            self.mqtt.loop_stop()
        except Exception:
            LOG.exception("Error while shutting down MQTT")


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    options = load_options()
    bridge = Bridge(options)

    def shutdown(signum, frame):
        LOG.info("Signal %s received; shutting down", signum)
        bridge.close()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    try:
        if options["simulation"]:
            bridge.connect()
            threading.Thread(
                target=bridge.status_loop,
                name="status-publisher",
                daemon=True,
            ).start()
            bridge.run_simulation()
        else:
            bridge.run_ant()
    except Exception:
        LOG.exception("Bridge terminated with an error")
        bridge.close()
        raise


if __name__ == "__main__":
    main()
