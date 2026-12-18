import logging
import types

import pytest


class FakeReactor:
    NEVER = float("inf")

    def __init__(self):
        self.now = 100.0
        self.timers = []

    def monotonic(self):
        self.now += 0.001
        return self.now

    def pause(self, waketime):
        self.now = max(self.now, waketime)

    def register_timer(self, callback, waketime=None):
        self.timers.append(callback)
        return callback

    def update_timer(self, timer, waketime):
        pass


class FakePrinter:
    command_error = RuntimeError
    config_error = ValueError

    def __init__(self):
        self.reactor = FakeReactor()
        self.objects = {}
        self.handlers = {}
        self.shutdowns = []
        self.mux_commands = {}
        self.objects["gcode"] = types.SimpleNamespace(
            register_mux_command=lambda cmd, key, value, func, desc=None: (
                self.mux_commands.__setitem__((cmd, value), func)
            )
        )

    def get_reactor(self):
        return self.reactor

    def get_start_args(self):
        return {}

    def add_object(self, name, obj):
        self.objects[name] = obj

    def lookup_object(self, name, default=None):
        return self.objects[name]

    def register_event_handler(self, event, callback):
        self.handlers[event] = callback

    def invoke_shutdown(self, msg):
        self.shutdowns.append(msg)


class FakeConfig:
    def __init__(self, printer, **options):
        self.printer = printer
        self.options = options

    def get_printer(self):
        return self.printer

    def get_name(self):
        return "temperature_sensor test"

    def get(self, name, default=None):
        return self.options.get(name, default)

    def getfloat(self, name, default=None, minval=None, maxval=None):
        return self.options.get(name, default)

    getboolean = get

    def getlist(self, name, default=None):
        return self.options.get(name, default)


class FakeRef:
    def __init__(self, **status):
        self.status = status

    def get_status(self, eventtime):
        return dict(self.status)


@pytest.fixture
def make_sensor(sgp40_module):
    def make(**options):
        printer = FakePrinter()
        sensor = sgp40_module.SGP40(FakeConfig(printer, **options))
        sensor._callback = lambda print_time, value: None
        sensor.min_temp = -100.0
        sensor.max_temp = 200.0
        return sensor

    return make


def response(sgp40_module, *words):
    out = []
    for word in words:
        data = [word >> 8, word & 0xFF]
        out += data + [sgp40_module._generate_crc(data)]
    return out


# --- CRC and tick conversion -------------------------------------------


def test_crc_matches_datasheet_example(sgp40_module):
    assert sgp40_module._generate_crc([0xBE, 0xEF]) == 0x92


def test_default_compensation_matches_datasheet(sgp40_module):
    # Datasheet default: 50 %RH -> 0x8000 (0xA2), 25 C -> 0x6666 (0x93)
    assert sgp40_module._humidity_to_ticks(50) == [0x80, 0x00, 0xA2]
    assert sgp40_module._temperature_to_ticks(25) == [0x66, 0x66, 0x93]


def test_ticks_cover_full_range(sgp40_module):
    assert sgp40_module._temperature_to_ticks(-45)[:2] == [0x00, 0x00]
    assert sgp40_module._temperature_to_ticks(130)[:2] == [0xFF, 0xFF]
    assert sgp40_module._humidity_to_ticks(0)[:2] == [0x00, 0x00]
    assert sgp40_module._humidity_to_ticks(100)[:2] == [0xFF, 0xFF]


def test_estimate_humidity_is_50_at_25c(sgp40_module):
    assert sgp40_module._estimate_humidity(25) == pytest.approx(50)


def test_estimate_humidity_falls_as_air_warms(sgp40_module):
    est = sgp40_module._estimate_humidity
    assert est(20) > est(25) > est(40)


@pytest.mark.parametrize("temp", [-30, 0, 25, 60, 100])
def test_estimate_humidity_in_range(sgp40_module, temp):
    assert 0 <= sgp40_module._estimate_humidity(temp) <= 100


# --- reading ------------------------------------------------------------


def test_read_decodes_words(sgp40_module, make_sensor):
    sensor = make_sensor()
    sensor.i2c.responses.append(response(sgp40_module, 0x1234, 0xABCD))
    assert sensor._read(2) == [0x1234, 0xABCD]


def test_read_logs_crc_mismatch(sgp40_module, make_sensor, caplog):
    sensor = make_sensor()
    bad = response(sgp40_module, 0x1234)
    bad[2] ^= 0xFF
    sensor.i2c.responses.append(bad)
    with caplog.at_level(logging.WARNING):
        assert sensor._read() == [0x1234]
    assert "Checksum error" in caplog.text


# --- measurement loop ---------------------------------------------------


def test_first_step_starts_measurement(sgp40_module, make_sensor):
    sensor = make_sensor()
    sensor._handle_step(0.0)
    cmd = sensor.i2c.writes[-1]
    assert cmd[:2] == sgp40_module.MEASURE_RAW_CMD_PREFIX
    assert cmd[2:] == [0x80, 0x00, 0xA2, 0x66, 0x66, 0x93]
    assert sensor._measuring


def test_second_step_reads_result(sgp40_module, make_sensor):
    sensor = make_sensor()
    sensor._handle_step(0.0)
    assert sensor.raw == 0  # nothing read yet
    # The algorithm ignores readings during its initial blackout.
    for step in range(1, 60):
        sensor.i2c.responses.append(response(sgp40_module, 30000))
        sensor._handle_step(float(step))
    assert sensor.raw == 10000.0
    assert sensor.voc > 0


def test_step_reschedules_by_sampling_interval(make_sensor):
    sensor = make_sensor(sampling_interval=2.0)
    now = sensor.reactor.monotonic()
    assert sensor._handle_step(0.0) == pytest.approx(now + 2.0, abs=0.1)


def test_reference_sensors_feed_compensation(sgp40_module, make_sensor):
    # Values deliberately differ from the 25 C / 50 %RH defaults.
    sensor = make_sensor(ref_temp_sensor="ref", ref_humidity_sensor="ref")
    sensor.printer.objects["ref"] = FakeRef(temperature=40.0, humidity=20.0)
    sensor._handle_step(0.0)
    assert sensor.temp == 40.0
    assert sensor.humidity == 20.0
    cmd = sensor.i2c.writes[-1]
    assert cmd[2:5] == sgp40_module._humidity_to_ticks(20.0)
    assert cmd[5:8] == sgp40_module._temperature_to_ticks(40.0)


def test_humidity_estimated_when_ref_lacks_it(make_sensor):
    sensor = make_sensor(ref_temp_sensor="ref", ref_humidity_sensor="ref")
    sensor.printer.objects["ref"] = FakeRef(temperature=40.0)
    sensor._handle_step(0.0)
    assert sensor.humidity < 50


def test_default_reference_is_25c(make_sensor):
    sensor = make_sensor()
    sensor._handle_step(0.0)
    assert sensor.temp == 25


def test_i2c_error_zeroes_state_and_backs_off(make_sensor):
    sensor = make_sensor()

    def fail(*args, **kwargs):
        raise RuntimeError("nack")

    sensor.i2c.i2c_write = fail
    now = sensor.reactor.monotonic()
    wake = sensor._handle_step(0.0)
    assert sensor.temp == sensor.humidity == 0.0
    assert not sensor._measuring
    assert wake == pytest.approx(now + 5.0, abs=0.1)


def test_callback_receives_latest_voc(sgp40_module, make_sensor):
    sensor = make_sensor()
    seen = []
    sensor._callback = lambda t, v: seen.append(v)
    sensor._handle_step(0.0)
    for step in range(1, 60):
        sensor.i2c.responses.append(response(sgp40_module, 30000))
        sensor._handle_step(float(step))
    assert len(seen) == 60
    assert seen[-1] == sensor.voc
    assert sensor.voc > 0  # past the algorithm's blackout


# --- heater gating ------------------------------------------------------


def heater(current, target):
    return types.SimpleNamespace(get_temp=lambda eventtime: (current, target))


@pytest.mark.parametrize(
    ("current", "target", "hot"),
    [(25, 0, False), (80, 0, True), (25, 200, True), (75, 0, False)],
)
def test_is_hot(make_sensor, current, target, hot):
    sensor = make_sensor()
    sensor._heaters = [heater(current, target)]
    assert sensor._is_hot(0.0) is hot


def test_calibration_pauses_while_hot(make_sensor):
    sensor = make_sensor()
    sensor._heaters = [heater(25, 200)]
    sensor._handle_step(0.0)
    assert sensor._gia.calibrating is False
    sensor._heaters = []
    sensor._handle_step(1.0)
    assert sensor._gia.calibrating is True


# --- sync_with ----------------------------------------------------------


def test_sync_peer_raises_variance_floor(sgp40_module, make_sensor):
    sensor = make_sensor()
    peer = make_sensor()
    peer._gia._mve_std = 150.0
    sensor._sync_peer = peer
    sensor._handle_step(0.0)
    sensor.i2c.responses.append(response(sgp40_module, 30000))
    sensor._handle_step(1.0)
    assert sensor._gia._mve_std >= 150.0


# --- G-code and status --------------------------------------------------


def test_reset_command_discards_learned_baseline(sgp40_module, make_sensor):
    sensor = make_sensor()
    fresh = sensor._gia.get_states()
    sensor._handle_step(0.0)
    for step in range(1, 120):
        sensor.i2c.responses.append(response(sgp40_module, 30000))
        sensor._handle_step(float(step))
    assert sensor._gia.get_states() != pytest.approx(fresh)
    sensor.printer.mux_commands[("RESET_SGP40", "test")](None)
    assert sensor._gia.get_states() == pytest.approx(fresh)


def test_query_marks_estimated_values(make_sensor):
    sensor = make_sensor()
    sensor._handle_step(0.0)
    out = []
    sensor.query_gcode(types.SimpleNamespace(respond_info=out.append))
    assert "Temperature: 25.00 C (estimated)" in out[0]
    assert "Humidity: 50.00 % (estimated)" in out[0]


def test_query_omits_estimate_marker_with_reference_sensors(make_sensor):
    sensor = make_sensor(ref_temp_sensor="ref", ref_humidity_sensor="ref")
    sensor.printer.objects["ref"] = FakeRef(temperature=30.0, humidity=45.0)
    sensor._handle_step(0.0)
    out = []
    sensor.query_gcode(types.SimpleNamespace(respond_info=out.append))
    assert "Temperature: 30.00 C\n" in out[0]
    assert "Humidity: 45.00 %\n" in out[0]
    assert "estimated" not in out[0]


def test_calibrate_stores_baseline(make_sensor):
    sensor = make_sensor()
    stored = {}
    sensor.printer.objects["configfile"] = types.SimpleNamespace(
        set=lambda section, key, value: stored.__setitem__((section, key), value)
    )
    sensor.calibrate_gcode(types.SimpleNamespace(respond_info=lambda msg: None))
    assert ("temperature_sensor test", "voc_mean") in stored
    assert ("temperature_sensor test", "voc_stddev") in stored


def test_saved_baseline_is_restored(make_sensor):
    sensor = make_sensor(voc_mean=12.5, voc_stddev=77.0)
    mean, std = sensor._gia.get_states()
    assert (mean, std) == pytest.approx((12.5, 77.0))


def test_get_status_reflects_state(make_sensor):
    sensor = make_sensor()
    sensor.temp, sensor.humidity, sensor.raw, sensor.voc = 31.5, 42.0, 9000.0, 87
    assert sensor.get_status(0.0) == {
        "temperature": 31.5,
        "humidity": 42.0,
        "gas_raw": 9000.0,
        "gas": 87,
    }


# --- reference sensor validation ----------------------------------------


def test_check_ref_sensor_requires_status(make_sensor):
    sensor = make_sensor()
    sensor.printer.objects["ref"] = object()
    with pytest.raises(ValueError):
        sensor._check_ref_sensor("ref", "temperature")


def test_check_ref_sensor_requires_field(make_sensor):
    sensor = make_sensor()
    sensor.printer.objects["ref"] = FakeRef(pressure=1.0)
    with pytest.raises(ValueError):
        sensor._check_ref_sensor("ref", "temperature")
