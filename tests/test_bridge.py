import json


def make_bridge(module, **overrides):
    options = {
        "simulation": True,
        "mqtt_base_topic": "home/trainer",
        "ant_device_id": 0,
        "hr_device_id": 0,
        "active_power_threshold": 20,
        "active_timeout_seconds": 15,
        "packet_stale_seconds": 5,
    }
    options.update(overrides)
    return module.Bridge(options)


def test_load_options_merges_file(tmp_path, monkeypatch, bridge_module):
    path = tmp_path / "options.json"
    path.write_text(json.dumps({"simulation": False, "ant_device_id": 123}))
    monkeypatch.setattr(bridge_module, "OPTIONS_PATH", path)

    result = bridge_module.load_options()

    assert result["simulation"] is False
    assert result["ant_device_id"] == 123


def test_resolve_mqtt_prefers_supervisor(monkeypatch, bridge_module):
    monkeypatch.setattr(
        bridge_module,
        "supervisor_mqtt_service",
        lambda: {
            "host": "broker",
            "port": 1884,
            "username": "sup-user",
            "password": "sup-pass",
            "ssl": True,
        },
    )

    result = bridge_module.resolve_mqtt({})

    assert result == {
        "host": "broker",
        "port": 1884,
        "username": "sup-user",
        "password": "sup-pass",
        "ssl": True,
    }


def test_resolve_mqtt_requires_supervisor(monkeypatch, bridge_module):
    monkeypatch.setattr(bridge_module, "supervisor_mqtt_service", lambda: None)

    try:
        bridge_module.resolve_mqtt({})
    except RuntimeError as exc:
        assert "Supervisor MQTT service is required" in str(exc)
    else:
        raise AssertionError("resolve_mqtt should fail closed without Supervisor MQTT")


def test_discovery_contains_smoothing_session_and_health_entities(bridge_module):
    bridge = make_bridge(bridge_module)
    bridge.publish_discovery()

    topics = {topic for topic, _, _ in bridge.mqtt.published}

    expected_suffixes = {
        "power_3s",
        "power_10s",
        "power_30s",
        "resistance",
        "heart_rate",
        "session_elapsed",
        "session_avg_power",
        "session_max_power",
        "session_avg_hr",
        "session_max_hr",
        "trainer_packet_age",
        "hr_packet_age",
        "trainer_signal_ok",
        "hr_signal_ok",
    }
    for suffix in expected_suffixes:
        assert any(f"/{suffix}/config" in topic for topic in topics)


def test_power_windows_and_session_stats(monkeypatch, bridge_module):
    clock = {"now": 100.0}
    monkeypatch.setattr(bridge_module.time, "monotonic", lambda: clock["now"])
    bridge = make_bridge(bridge_module)

    bridge.update(power=100, cadence=80, heart_rate=120, trainer_packet=True, hr_packet=True)
    clock["now"] = 102.0
    bridge.update(power=200, cadence=85, heart_rate=130, trainer_packet=True, hr_packet=True)
    clock["now"] = 106.0
    bridge.update(power=300, cadence=90, heart_rate=140, trainer_packet=True, hr_packet=True)

    assert bridge.latest["power_3s"] == 300
    assert bridge.latest["power_10s"] == 200
    assert bridge.latest["power_30s"] == 200
    assert bridge.latest["session_avg_power"] == 200
    assert bridge.latest["session_max_power"] == 300
    assert bridge.latest["session_avg_hr"] == 130
    assert bridge.latest["session_max_hr"] == 140
    assert bridge.latest["active"] is True


def test_signal_health_goes_stale(monkeypatch, bridge_module):
    clock = {"now": 100.0}
    monkeypatch.setattr(bridge_module.time, "monotonic", lambda: clock["now"])
    bridge = make_bridge(bridge_module, packet_stale_seconds=5)

    bridge.update(power=100, heart_rate=120, trainer_packet=True, hr_packet=True)
    assert bridge.latest["trainer_signal_ok"] is True
    assert bridge.latest["hr_signal_ok"] is True

    clock["now"] = 106.0
    bridge.publish_state()

    assert bridge.latest["trainer_signal_ok"] is False
    assert bridge.latest["hr_signal_ok"] is False
    assert bridge.latest["trainer_packet_age"] == 6.0
    assert bridge.latest["hr_packet_age"] == 6.0


def test_session_ends_after_inactivity(monkeypatch, bridge_module):
    clock = {"now": 100.0}
    monkeypatch.setattr(bridge_module.time, "monotonic", lambda: clock["now"])
    bridge = make_bridge(bridge_module, active_timeout_seconds=15)

    bridge.update(power=100, trainer_packet=True)
    assert bridge.latest["active"] is True
    assert bridge.session_started is not None

    clock["now"] = 116.0
    bridge.publish_state()

    assert bridge.latest["active"] is False
    assert bridge.latest["session_elapsed"] == 0
    assert bridge.session_started is None


def test_invalid_hr_and_cadence_are_ignored(bridge_module):
    bridge = make_bridge(bridge_module)
    bridge.latest["heart_rate"] = 120
    bridge.latest["cadence"] = 80

    bridge.update(heart_rate=300, cadence=255)

    assert bridge.latest["heart_rate"] == 120
    assert bridge.latest["cadence"] == 80


def test_resistance_is_recorded_as_percentage(bridge_module):
    bridge = make_bridge(bridge_module)

    bridge.update(resistance=37.5)

    assert bridge.latest["resistance"] == 37.5


def test_invalid_resistance_is_ignored(bridge_module):
    bridge = make_bridge(bridge_module)
    bridge.latest["resistance"] = 25.0

    bridge.update(resistance=101)

    assert bridge.latest["resistance"] == 25.0


def test_speed_is_converted_from_mps_to_kph(bridge_module):
    bridge = make_bridge(bridge_module)

    bridge.update(speed=10)

    assert bridge.latest["speed"] == 36.0


def test_connect_publishes_availability_discovery_and_state(bridge_module):
    bridge = make_bridge(bridge_module)

    bridge.connect()

    assert bridge.mqtt.connected == ("mqtt.test", 1883, 60)
    assert bridge.mqtt.credentials == ("user", "pass")
    assert ("home/trainer/availability", "online", True) in bridge.mqtt.published
    assert any(topic.endswith("/config") for topic, _, _ in bridge.mqtt.published)
    assert any(topic == "home/trainer/state" for topic, _, _ in bridge.mqtt.published)


def test_supervisor_mqtt_service_without_token(monkeypatch, bridge_module):
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    assert bridge_module.real_supervisor_mqtt_service() is None


def test_supervisor_mqtt_service_success(monkeypatch, bridge_module):
    monkeypatch.setenv("SUPERVISOR_TOKEN", "token")

    class FakeResponse:
        status = 200

        def read(self, *args, **kwargs):
            return b'{"result":"ok","data":{"host":"broker","port":1883}}'

    class FakeConnection:
        def __init__(self, host, timeout):
            assert host == "supervisor"
            assert timeout == 5
            self.closed = False

        def request(self, method, path, headers):
            assert method == "GET"
            assert path == "/services/mqtt"
            assert headers["Authorization"] == "Bearer token"

        def getresponse(self):
            return FakeResponse()

        def close(self):
            self.closed = True

    monkeypatch.setattr(bridge_module.http.client, "HTTPConnection", FakeConnection)
    result = bridge_module.real_supervisor_mqtt_service()

    assert result == {"host": "broker", "port": 1883}


def test_supervisor_mqtt_service_non_200(monkeypatch, bridge_module):
    monkeypatch.setenv("SUPERVISOR_TOKEN", "token")

    class FakeResponse:
        status = 503

    class FakeConnection:
        def __init__(self, host, timeout):
            pass

        def request(self, method, path, headers):
            pass

        def getresponse(self):
            return FakeResponse()

        def close(self):
            pass

    monkeypatch.setattr(bridge_module.http.client, "HTTPConnection", FakeConnection)
    assert bridge_module.real_supervisor_mqtt_service() is None


def test_simulation_runs_and_stops(bridge_module):
    bridge = make_bridge(bridge_module)

    class FakeStop:
        def __init__(self):
            self.calls = 0

        def is_set(self):
            self.calls += 1
            return self.calls > 4

        def wait(self, seconds):
            return False

    bridge.stop = FakeStop()
    bridge.run_simulation()

    assert bridge.latest["ant_device_id"] == 99999
    assert bridge.latest["hr_device_id"] == 88888
    assert any(topic == "home/trainer/state" for topic, _, _ in bridge.mqtt.published)


def test_close_marks_bridge_offline(bridge_module):
    bridge = make_bridge(bridge_module)
    bridge.close()

    assert ("home/trainer/availability", "offline", True) in bridge.mqtt.published


def test_simulation_profile_covers_all_power_zones_slowly(bridge_module):
    # Profile is designed around the current 215 W FTP used by the HA cockpit.
    ftp = 215
    steps = bridge_module.SIMULATION_STEPS

    assert len(steps) >= 8
    powers = [step["power"] for step in steps if step["power"] > 0]
    durations = [step["duration"] for step in steps if step["power"] > 0]

    def zone(power):
        ratio = power / ftp
        if ratio < 0.56:
            return "Z1"
        if ratio < 0.76:
            return "Z2"
        if ratio < 0.91:
            return "Z3"
        if ratio < 1.06:
            return "Z4"
        if ratio < 1.21:
            return "Z5"
        return "Z6"

    zones = [zone(power) for power in powers]
    for required in ("Z1", "Z2", "Z3", "Z4", "Z5", "Z6"):
        assert required in zones

    # Give the dashboard enough time to make each zone transition visually obvious.
    assert min(durations) >= 20

    # The profile should rise through the zones and then come back down.
    peak_index = powers.index(max(powers))
    assert powers[:peak_index + 1] == sorted(powers[:peak_index + 1])
    assert powers[peak_index:] == sorted(powers[peak_index:], reverse=True)


def test_drop_privileges_from_root(monkeypatch, bridge_module):
    calls = []
    monkeypatch.setattr(bridge_module.os, "geteuid", lambda: 0)
    monkeypatch.setattr(bridge_module.os, "setgroups", lambda groups: calls.append(("groups", groups)))
    monkeypatch.setattr(bridge_module.os, "setgid", lambda gid: calls.append(("gid", gid)))
    monkeypatch.setattr(bridge_module.os, "setuid", lambda uid: calls.append(("uid", uid)))

    bridge_module.drop_privileges()

    assert calls == [
        ("groups", []),
        ("gid", 10001),
        ("uid", 10001),
    ]


def test_drop_privileges_is_noop_when_already_unprivileged(monkeypatch, bridge_module):
    calls = []
    monkeypatch.setattr(bridge_module.os, "geteuid", lambda: 10001)
    monkeypatch.setattr(bridge_module.os, "setgroups", lambda groups: calls.append(("groups", groups)))
    monkeypatch.setattr(bridge_module.os, "setgid", lambda gid: calls.append(("gid", gid)))
    monkeypatch.setattr(bridge_module.os, "setuid", lambda uid: calls.append(("uid", uid)))

    bridge_module.drop_privileges()

    assert calls == []


def test_open_ant_node_claims_before_privilege_drop(monkeypatch, bridge_module):
    events = []
    sentinel = object()

    def node_factory():
        events.append("node_opened")
        return sentinel

    monkeypatch.setattr(
        bridge_module,
        "drop_privileges",
        lambda: events.append("privileges_dropped"),
    )

    result = bridge_module.open_ant_node(node_factory)

    assert result is sentinel
    assert events == ["node_opened", "privileges_dropped"]


def test_stop_ant_node_disposes_usb_without_kernel_reattach(monkeypatch, bridge_module):
    events = []

    class FakeDriver:
        def __init__(self):
            self.dev = object()

        def close(self):
            events.append("reattach_attempt")

    class FakeAnt:
        def __init__(self):
            self._driver = FakeDriver()

    class FakeNode:
        def __init__(self):
            self.ant = FakeAnt()

        def stop(self):
            events.append("node_stop")
            self.ant._driver.close()

    monkeypatch.setattr(
        bridge_module,
        "dispose_usb_resources",
        lambda dev: events.append(("dispose", dev)),
    )

    node = FakeNode()
    dev = node.ant._driver.dev

    bridge_module.stop_ant_node(node)

    assert events == [("dispose", dev), "node_stop"]


def test_run_ant_cleanup_uses_safe_stop_helper(bridge_module):
    import inspect

    source = inspect.getsource(bridge_module.Bridge.run_ant)

    assert "stop_ant_node(node)" in source
    assert "            node.stop()" not in source


def test_packet_age_is_zero_while_signal_is_fresh_and_coarse_when_stale(monkeypatch, bridge_module):
    clock = {"now": 100.0}
    monkeypatch.setattr(bridge_module.time, "monotonic", lambda: clock["now"])
    bridge = make_bridge(bridge_module, packet_stale_seconds=5)

    bridge.update(power=0, heart_rate=120, trainer_packet=True, hr_packet=True)

    clock["now"] = 102.7
    bridge.publish_state()
    assert bridge.latest["trainer_signal_ok"] is True
    assert bridge.latest["hr_signal_ok"] is True
    assert bridge.latest["trainer_packet_age"] == 0
    assert bridge.latest["hr_packet_age"] == 0

    clock["now"] = 106.9
    bridge.publish_state()
    assert bridge.latest["trainer_signal_ok"] is False
    assert bridge.latest["hr_signal_ok"] is False
    assert bridge.latest["trainer_packet_age"] == 6
    assert bridge.latest["hr_packet_age"] == 6


def scan_packet(profile, device_id, page, transmission_type=5):
    return bytes(list(page) + [0x80, device_id & 255, device_id >> 8,
                               profile, transmission_type])


def test_scan_separates_multiple_power_sources(bridge_module):
    bridge = make_bridge(bridge_module, ant_device_id=15550, hr_device_id=10234)
    scan = bridge_module.ScanCapture(bridge)
    # FE-C 150 W and bicycle power 175 W, then another power meter at 200 W.
    scan.on_packet(scan_packet(17, 15550, [25, 1, 80, 0, 0, 150, 0, 0]))
    scan.on_packet(scan_packet(11, 12345, [16, 1, 178, 81, 0, 0, 175, 0]))
    scan.on_packet(scan_packet(11, 38513, [16, 1, 255, 82, 0, 0, 200, 0]))
    scan.publish_states()
    assert bridge.latest["power"] == 150
    assert scan.devices["11_12345_5"]["values"]["power"][0] == 175
    assert scan.devices["11_38513_5"]["values"]["power"][0] == 200
    assert scan.devices["11_12345_5"]["values"]["right_balance"][0] == 50
    assert "right_balance" not in scan.devices["11_38513_5"]["values"]
    topics = [topic for topic, _, _ in bridge.mqtt.published]
    assert "home/trainer/devices/11_12345_5/raw" in topics
    assert "home/trainer/devices/11_38513_5/state" in topics


def test_scan_unknown_and_hr_do_not_overwrite_primary(bridge_module):
    bridge = make_bridge(bridge_module, ant_device_id=15550, hr_device_id=10234)
    scan = bridge_module.ScanCapture(bridge)
    scan.on_packet(scan_packet(120, 10234, [0, 0, 0, 0, 0, 0, 1, 112]))
    scan.on_packet(scan_packet(120, 2345, [0, 0, 0, 0, 0, 0, 1, 130]))
    scan.on_packet(scan_packet(40, 42, [1, 0, 0, 0, 0, 0, 0, 0]))
    scan.on_packet(bytes(8))
    assert bridge.latest["heart_rate"] == 112
    assert "40_42_5" in scan.devices
    assert len(scan.devices) == 3
    assert any(topic == "home/trainer/devices/40_42_5/raw"
               for topic, _, _ in bridge.mqtt.published)


def test_scan_stale_device_stops_publishing(monkeypatch, bridge_module):
    clock = {"now": 100.0}
    monkeypatch.setattr(bridge_module.time, "monotonic", lambda: clock["now"])
    bridge = make_bridge(bridge_module)
    scan = bridge_module.ScanCapture(bridge)
    scan.on_packet(scan_packet(11, 42, [16, 1, 255, 80, 0, 0, 150, 0]))
    scan.publish_states()
    topic = "home/trainer/devices/11_42_5/state"
    n = sum(t == topic for t, _, _ in bridge.mqtt.published)
    assert n == 1
    clock["now"] = 106
    scan.publish_states()
    assert sum(t == topic for t, _, _ in bridge.mqtt.published) == n


def test_mqtt_reconnect_restores_availability_and_discovery(bridge_module):
    bridge = make_bridge(bridge_module)
    bridge.on_mqtt_connect(bridge.mqtt, None, None, 0, None)
    assert ("home/trainer/availability", "online", True) in bridge.mqtt.published
    assert any(topic.endswith("/config") for topic, _, _ in bridge.mqtt.published)
