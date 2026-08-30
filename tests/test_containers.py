from copy import deepcopy

import pytest

from anova_wifi.web_socket_containers import (
    AnovaA3State,
    AnovaState,
    build_a3_payload,
    build_a6_a7_payload,
    build_wifi_cooker_state_body,
)
from tests.example_data import (
    A3_MESSAGE,
    A4_MESSAGE,
    A6_MESSAGE,
    A7_COOKING,
    A7_MESSAGE,
)


def test_a4_payload_while_maintaining():
    """The device keeps counting job-status.cook-time-remaining upward once the
    timer expires, rather than resetting it - it must be reported as
    time_maintaining, not as a countdown that counts up."""
    message = deepcopy(A4_MESSAGE)
    state = message["payload"]["state"]
    state["job-status"]["state"] = "MAINTAINING"
    state["job-status"]["cook-time-remaining"] = 245

    resp = build_wifi_cooker_state_body(state).to_apc_update()
    assert resp.sensor.state == AnovaState.maintaining.name
    assert resp.sensor.cook_time_remaining == 0
    assert resp.sensor.time_maintaining == 245
    assert resp.binary_sensor.maintaining is True


def test_a4_payload_ready_to_cook():
    """A real device push uses this state at boot, before any job starts -
    it must parse, not raise ValueError."""
    message = deepcopy(A4_MESSAGE)
    state = message["payload"]["state"]
    state["job-status"]["state"] = "START_COOK"

    resp = build_wifi_cooker_state_body(state).to_apc_update()
    assert resp.sensor.state == AnovaState.ready_to_cook.name


def test_a4_payload_unrecognized_state():
    """An undocumented job-status.state value must degrade to 'unknown'
    rather than raising and killing the websocket message listener."""
    message = deepcopy(A4_MESSAGE)
    state = message["payload"]["state"]
    state["job-status"]["state"] = "STOP_COOK"

    resp = build_wifi_cooker_state_body(state).to_apc_update()
    assert resp.sensor.state == AnovaState.unknown.name


def test_a3_payload():
    resp = build_a3_payload(A3_MESSAGE["payload"]["state"])
    # The fixture reports Fahrenheit - temperatures must be normalized to
    # Celsius so APCUpdateSensor keeps a consistent contract across devices.
    assert resp.sensor.target_temperature == pytest.approx((96.1 - 32) * 5 / 9)
    assert resp.sensor.water_temperature == pytest.approx((96.1 - 32) * 5 / 9)
    assert resp.sensor.cook_time == 840
    assert resp.sensor.a3_state == AnovaA3State.cooking.name
    assert resp.sensor.cook_time_remaining == 840
    assert resp.binary_sensor.cooking is True
    assert resp.binary_sensor.preheating is False
    assert resp.binary_sensor.maintaining is False


def test_a3_idle_without_job():
    message = deepcopy(A3_MESSAGE)
    state = message["payload"]["state"]
    state["isCooking"] = False
    state["currentJob"] = None

    resp = build_a3_payload(state)
    assert resp.sensor.a3_state == AnovaA3State.no_state.name
    assert resp.sensor.cook_time == 0
    assert resp.sensor.target_temperature == pytest.approx((96.1 - 32) * 5 / 9)
    assert resp.binary_sensor.cooking is False


def test_a4_payload():
    resp = build_wifi_cooker_state_body(A4_MESSAGE["payload"]["state"]).to_apc_update()
    # Ensure some of the basics
    assert resp.sensor.target_temperature == 66.11
    assert resp.sensor.state == AnovaState.cooking.name
    assert resp.sensor.cook_time_remaining == 0
    assert resp.sensor.time_maintaining == 0


def test_a7_payload():
    resp = build_a6_a7_payload(A7_MESSAGE["payload"]["state"])
    assert resp.sensor.mode == "idle"
    assert resp.sensor.state == AnovaState.no_state.name
    assert resp.sensor.cook_time == 36000
    assert resp.sensor.cook_time_remaining == 0
    assert resp.binary_sensor.cooking is False
    assert resp.binary_sensor.preheating is False
    assert resp.binary_sensor.maintaining is False


def test_a7_cooking():
    resp = build_a6_a7_payload(A7_COOKING["payload"]["state"])
    assert resp.sensor.mode == "cook"
    assert resp.sensor.state == AnovaState.cooking.name
    assert resp.sensor.cook_time == 1200
    assert resp.sensor.cook_time_remaining == 1154
    assert resp.binary_sensor.cooking is True
    assert resp.binary_sensor.preheating is False
    assert resp.binary_sensor.maintaining is False


def test_a7_preheating():
    message = deepcopy(A7_COOKING)
    state = message["payload"]["state"]
    state["nodes"]["timer"]["mode"] = "running"
    state["cook"]["activeStageMode"] = "entering"

    resp = build_a6_a7_payload(state)
    assert resp.sensor.mode == "cook"
    assert resp.sensor.state == AnovaState.preheating.name
    assert resp.sensor.cook_time == 1200
    assert resp.sensor.cook_time_remaining == 1200
    assert resp.binary_sensor.cooking is True
    assert resp.binary_sensor.preheating is True
    assert resp.binary_sensor.maintaining is False


def test_a7_timer_expired():
    message = deepcopy(A7_COOKING)
    state = message["payload"]["state"]
    state["nodes"]["timer"]["mode"] = "completed"
    state["cook"]["activeStageMode"] = "running"

    resp = build_a6_a7_payload(state)
    assert resp.sensor.mode == "cook"
    assert resp.sensor.state == AnovaState.timer_expired.name
    assert resp.sensor.cook_time == 1200
    assert resp.sensor.cook_time_remaining == 0
    assert resp.binary_sensor.cooking is True
    assert resp.binary_sensor.preheating is False
    assert resp.binary_sensor.maintaining is True


def test_a7_cooking_without_timestamps():
    message = deepcopy(A7_COOKING)
    state = message["payload"]["state"]
    state["nodes"]["timer"].pop("startedAtTimestamp")
    state.pop("updatedTimestamp")

    resp = build_a6_a7_payload(state)
    assert resp.sensor.mode == "cook"
    assert resp.sensor.state == AnovaState.cooking.name
    assert resp.sensor.cook_time == 1200
    assert resp.sensor.cook_time_remaining == 1200
    assert resp.binary_sensor.cooking is True
    assert resp.binary_sensor.preheating is False
    assert resp.binary_sensor.maintaining is False


def test_a6_payload():
    resp = build_a6_a7_payload(A6_MESSAGE["payload"]["state"])
    assert resp.sensor.mode == "idle"
    assert resp.sensor.cook_time == 7200
    assert resp.sensor.target_temperature == 57.2
