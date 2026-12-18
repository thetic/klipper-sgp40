"""Startup, I2C error handling and reference-sensor integration."""

import logging
import types

import pytest
from helpers import FakeRef, response

# --- _SafeTransferCmd ---------------------------------------------------


class FakeTransferCmd:
    def __init__(self, status="SUCCESS"):
        self.status = status
        self.calls = []

    def send(self, data=(), minclock=0, reqclock=0, retry=True):
        self.calls.append(
            {"data": data, "minclock": minclock, "reqclock": reqclock, "retry": retry}
        )
        return {"i2c_bus_status": self.status, "response": [1, 2, 3]}


def safe_cmd(sgp40_module, original, fileoutput=False):
    mcu = types.SimpleNamespace(is_fileoutput=lambda: fileoutput)
    return sgp40_module._SafeTransferCmd(original, RuntimeError, mcu, "mcu0", 0x59)


def test_safe_cmd_returns_successful_reply(sgp40_module):
    cmd = safe_cmd(sgp40_module, FakeTransferCmd())
    assert cmd.send([1])["response"] == [1, 2, 3]


@pytest.mark.parametrize("status", ["NACK", "TIMEOUT"])
def test_safe_cmd_raises_instead_of_shutting_down(sgp40_module, status):
    cmd = safe_cmd(sgp40_module, FakeTransferCmd(status))
    with pytest.raises(RuntimeError) as excinfo:
        cmd.send([1])
    message = str(excinfo.value)
    assert "mcu0" in message and "89" in message and status in message


def test_safe_cmd_forwards_arguments(sgp40_module):
    original = FakeTransferCmd()
    safe_cmd(sgp40_module, original).send([7], minclock=5, reqclock=6, retry=False)
    assert original.calls == [
        {"data": [7], "minclock": 5, "reqclock": 6, "retry": False}
    ]


def test_safe_cmd_passes_through_in_file_output_mode(sgp40_module):
    # The file-output command object does not accept `retry`, and there is no
    # reply to check.
    calls = []

    class FileOutputCmd:
        def send(self, data=(), minclock=0, reqclock=0):
            calls.append(data)

    cmd = safe_cmd(sgp40_module, FileOutputCmd(), fileoutput=True)
    assert cmd.send([1]) is None
    assert calls == [[1]]


# --- _patch_i2c ---------------------------------------------------------


def fake_bus_i2c(status="NACK"):
    mcu = types.SimpleNamespace(is_fileoutput=lambda: False, get_name=lambda: "mcu0")
    return types.SimpleNamespace(
        mcu=mcu, i2c_address=0x76, i2c_transfer_cmd=FakeTransferCmd(status)
    )


def test_patch_i2c_turns_nacks_into_exceptions(sgp40_module, make_sensor):
    sensor = make_sensor()
    i2c = fake_bus_i2c("NACK")
    sensor._patch_i2c(i2c)
    with pytest.raises(RuntimeError):
        i2c.i2c_transfer_cmd.send([1])


def test_patch_i2c_is_idempotent(sgp40_module, make_sensor):
    sensor = make_sensor()
    i2c = fake_bus_i2c()
    original = i2c.i2c_transfer_cmd
    sensor._patch_i2c(i2c)
    patched = i2c.i2c_transfer_cmd
    sensor._patch_i2c(i2c)
    assert i2c.i2c_transfer_cmd is patched
    assert patched._original_cmd is original


def test_patch_i2c_leaves_buses_that_already_raise(make_sensor):
    # Kalico and newer Klipper firmware raise command_error natively and have
    # no i2c_transfer_cmd to wrap.
    sensor = make_sensor()
    i2c = types.SimpleNamespace()
    sensor._patch_i2c(i2c)
    assert not hasattr(i2c, "i2c_transfer_cmd")


# --- reference sensor registration --------------------------------------


class FakeBME(FakeRef):
    def __init__(self, temp=25.0, **status):
        super().__init__(temperature=temp, humidity=40.0, **status)
        self.i2c = fake_bus_i2c()
        self.sample_timer = object()
        self.temp = temp


def test_ref_sensor_i2c_is_patched_and_tracked_once(make_sensor):
    sensor = make_sensor(ref_temp_sensor="bme", ref_humidity_sensor="bme")
    bme = FakeBME()
    sensor.printer.objects["bme"] = bme
    sensor._check_ref_sensor("bme", "temperature")
    sensor._check_ref_sensor("bme")
    assert sensor._ref_sensors == [bme]
    assert type(bme.i2c.i2c_transfer_cmd).__name__ == "_SafeTransferCmd"


def test_ref_sensor_without_i2c_is_not_tracked(make_sensor):
    sensor = make_sensor()
    sensor.printer.objects["thermistor"] = FakeRef(temperature=20.0)
    sensor._check_ref_sensor("thermistor", "temperature")
    assert sensor._ref_sensors == []


# --- BME280 recovery ----------------------------------------------------


def test_stopped_ref_sensor_timer_is_restarted(make_sensor):
    sensor = make_sensor(ref_temp_sensor="bme", ref_humidity_sensor="bme")
    bme = FakeBME(temp=0.0)  # how the BME280 driver reports an I2C error
    sensor.printer.objects["bme"] = bme
    sensor._check_ref_sensor("bme", "temperature")
    sensor._handle_step(0.0)
    updates = sensor.reactor.updates
    assert [timer for timer, _ in updates] == [bme.sample_timer]
    assert updates[0][1] == pytest.approx(sensor.reactor.now + 1.0, abs=0.1)


def test_healthy_ref_sensor_timer_is_left_alone(make_sensor):
    sensor = make_sensor(ref_temp_sensor="bme", ref_humidity_sensor="bme")
    bme = FakeBME(temp=25.0)
    sensor.printer.objects["bme"] = bme
    sensor._check_ref_sensor("bme", "temperature")
    sensor._handle_step(0.0)
    assert sensor.reactor.updates == []


# --- connect / init -----------------------------------------------------


def connect(sensor, self_test=0xD400, sgp40_module=None):
    sensor.i2c.responses.append(response(sgp40_module, self_test))
    sensor._handle_connect()


def test_connect_initializes_sensor_in_order(sgp40_module, make_sensor):
    sensor = make_sensor()
    connect(sensor, sgp40_module=sgp40_module)
    assert sensor.i2c.writes == [
        sgp40_module.HEATER_OFF_CMD,
        sgp40_module.SELF_TEST_CMD,
    ]


def test_connect_starts_the_sampling_timer(sgp40_module, make_sensor):
    sensor = make_sensor()
    connect(sensor, sgp40_module=sgp40_module)
    assert sensor.reactor.timers == [sensor._handle_step]
    assert sensor.reactor.updates == [(sensor._handle_step, sensor.reactor.NOW)]


def test_connect_patches_the_sensor_bus(sgp40_module, make_sensor):
    sensor = make_sensor()
    sensor.i2c.i2c_transfer_cmd = FakeTransferCmd()
    sensor.i2c.mcu = types.SimpleNamespace(
        is_fileoutput=lambda: False, get_name=lambda: "mcu0"
    )
    sensor.i2c.i2c_address = 0x59
    connect(sensor, sgp40_module=sgp40_module)
    assert type(sensor.i2c.i2c_transfer_cmd).__name__ == "_SafeTransferCmd"


def test_failed_self_test_is_logged_but_not_fatal(sgp40_module, make_sensor, caplog):
    sensor = make_sensor()
    with caplog.at_level(logging.ERROR):
        connect(sensor, self_test=0x1234, sgp40_module=sgp40_module)
    assert "Self test error" in caplog.text
    assert sensor.reactor.timers  # still starts sampling


def test_passing_self_test_logs_nothing(sgp40_module, make_sensor, caplog):
    sensor = make_sensor()
    with caplog.at_level(logging.ERROR):
        connect(sensor, sgp40_module=sgp40_module)
    assert caplog.text == ""


def test_unresponsive_sensor_is_a_hard_failure_at_connect(make_sensor):
    sensor = make_sensor()

    def nack(*args, **kwargs):
        raise RuntimeError("nack")

    sensor.i2c.i2c_write = nack
    with pytest.raises(RuntimeError):
        sensor._handle_connect()
    assert sensor.reactor.timers == []


def test_connect_resolves_sync_peer(sgp40_module, make_sensor):
    sensor = make_sensor(sync_with="other")
    peer = make_sensor()
    sensor.printer.objects["sgp40 other"] = peer
    connect(sensor, sgp40_module=sgp40_module)
    assert sensor._sync_peer is peer


def test_connect_rejects_ref_sensor_without_temperature(sgp40_module, make_sensor):
    sensor = make_sensor(ref_temp_sensor="ref")
    sensor.printer.objects["ref"] = FakeRef(pressure=1.0)
    with pytest.raises(ValueError):
        connect(sensor, sgp40_module=sgp40_module)


def test_connect_accepts_humidity_sensor_that_reports_late(sgp40_module, make_sensor):
    # The BME280 only starts reporting humidity after it has connected.
    sensor = make_sensor(ref_humidity_sensor="ref")
    sensor.printer.objects["ref"] = FakeRef(temperature=20.0)
    connect(sensor, sgp40_module=sgp40_module)


# --- heaters ------------------------------------------------------------


def test_ready_looks_up_configured_heaters(make_sensor):
    sensor = make_sensor(heater=["extruder", "extruder1"])
    looked_up = []

    def lookup_heater(name):
        looked_up.append(name)
        return name

    sensor.printer.objects["heaters"] = types.SimpleNamespace(
        lookup_heater=lookup_heater
    )
    sensor._handle_ready()
    assert looked_up == ["extruder", "extruder1"]
    assert sensor._heaters == ["extruder", "extruder1"]


def test_heater_defaults_to_extruder(make_sensor):
    assert make_sensor().heater_names == ("extruder",)


# --- recovery from I2C errors -------------------------------------------


def test_read_failure_backs_off_and_skips_stale_read(sgp40_module, make_sensor):
    sensor = make_sensor()
    sensor._handle_step(0.0)  # starts a measurement
    assert sensor._measuring

    # The read of that measurement fails.
    sensor.i2c.i2c_read = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("nack"))
    sensor._handle_step(1.0)
    assert not sensor._measuring
    assert sensor.temp == sensor.humidity == 0.0

    # The next step must start a fresh measurement rather than read again.
    def unexpected_read(*args, **kwargs):
        raise AssertionError("read without a measurement in flight")

    sensor.i2c.i2c_read = unexpected_read
    sensor._handle_step(6.0)
    assert sensor._measuring
    assert sensor.i2c.writes[-1][:2] == sgp40_module.MEASURE_RAW_CMD_PREFIX


def test_sensor_keeps_running_after_transient_error(sgp40_module, make_sensor):
    sensor = make_sensor()
    sensor._handle_step(0.0)
    fail = {"on": True}
    real_write = sensor.i2c.i2c_write

    def flaky_write(data, **kwargs):
        if fail["on"]:
            raise RuntimeError("nack")
        real_write(data, **kwargs)

    sensor.i2c.i2c_write = flaky_write
    assert sensor._handle_step(1.0) < sensor.reactor.NEVER  # rescheduled
    fail["on"] = False
    for step in range(2, 60):
        sensor.i2c.responses.append(response(sgp40_module, 30000))
        sensor._handle_step(float(step))
    assert sensor.voc > 0
