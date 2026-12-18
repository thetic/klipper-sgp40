"""Pure protocol helpers: CRC, ticks, compensation, decoding, formatting."""

import pytest

# --- CRC and tick conversion -------------------------------------------


def test_crc_matches_datasheet_example(core_module):
    assert core_module.generate_crc([0xBE, 0xEF]) == 0x92


def test_default_compensation_matches_datasheet(core_module):
    # Datasheet default: 50 %RH -> 0x8000 (0xA2), 25 C -> 0x6666 (0x93)
    assert core_module.humidity_to_ticks(50) == [0x80, 0x00, 0xA2]
    assert core_module.temperature_to_ticks(25) == [0x66, 0x66, 0x93]


def test_ticks_cover_full_range(core_module):
    assert core_module.temperature_to_ticks(-45)[:2] == [0x00, 0x00]
    assert core_module.temperature_to_ticks(130)[:2] == [0xFF, 0xFF]
    assert core_module.humidity_to_ticks(0)[:2] == [0x00, 0x00]
    assert core_module.humidity_to_ticks(100)[:2] == [0xFF, 0xFF]


def test_estimate_humidity_is_50_at_25c(core_module):
    assert core_module.estimate_humidity(25) == pytest.approx(50)


def test_estimate_humidity_falls_as_air_warms(core_module):
    est = core_module.estimate_humidity
    assert est(20) > est(25) > est(40)


@pytest.mark.parametrize("temp", [-30, 0, 25, 60, 100])
def test_estimate_humidity_in_range(core_module, temp):
    assert 0 <= core_module.estimate_humidity(temp) <= 100


# --- measure command ----------------------------------------------------


def test_measure_command_matches_datasheet_default(core_module):
    # Datasheet default compensation: 50 %RH then 25 C, each with its CRC.
    command = core_module.build_measure_command(50, 25)
    assert command == [0x26, 0x0F, 0x80, 0x00, 0xA2, 0x66, 0x66, 0x93]


def test_measure_command_orders_humidity_before_temperature(core_module):
    # 0 %RH and -45 C both encode as 0x0000, whose CRC is 0x81.
    zero = [0x00, 0x00, 0x81]
    assert core_module.build_measure_command(0, 130)[2:5] == zero
    assert core_module.build_measure_command(100, -45)[5:8] == zero


# --- compensation selection ---------------------------------------------


@pytest.mark.parametrize(
    ("temperature", "humidity", "expected_temp", "expected_humidity"),
    [
        (None, None, 25, 50),  # no references: 25 C, 50 %RH
        (None, 40.0, 25, 40.0),  # humidity reference only
        (30.0, 45.0, 30.0, 45.0),  # both references used as-is
        (25, 0.0, 25, 0.0),  # 0 %RH is a reading, not "missing"
        (0.0, 30.0, 0.0, 30.0),  # so is 0 C
    ],
)
def test_choose_compensation(
    core_module, temperature, humidity, expected_temp, expected_humidity
):
    assert core_module.choose_compensation(temperature, humidity) == (
        expected_temp,
        expected_humidity,
    )


@pytest.mark.parametrize("temperature", [0.0, 10.0, 40.0, 60.0])
def test_missing_humidity_is_estimated_from_temperature(core_module, temperature):
    _, humidity = core_module.choose_compensation(temperature, None)
    assert humidity == core_module.estimate_humidity(temperature)


# --- heater gating ------------------------------------------------------


@pytest.mark.parametrize(
    ("readings", "hot"),
    [
        ([], False),  # no heaters configured
        ([(25.0, 0.0)], False),
        ([(75.0, 0.0)], False),  # must rise *above* the threshold
        ([(75.1, 0.0)], True),
        ([(25.0, 200.0)], True),  # heating, even while still cold
        ([(25.0, 0.0), (25.0, 60.0)], True),  # any heater counts
        ([(25.0, 0.0), (30.0, 0.0)], False),
    ],
)
def test_is_hot(core_module, readings, hot):
    assert core_module.is_hot(readings, 75.0) is hot


def test_is_hot_uses_the_threshold(core_module):
    assert core_module.is_hot([(60.0, 0.0)], 50.0)
    assert not core_module.is_hot([(60.0, 0.0)], 75.0)


# --- reply decoding -----------------------------------------------------


def frame(core_module, *words):
    out = []
    for word in words:
        data = [word >> 8, word & 0xFF]
        out += data + [core_module.generate_crc(data)]
    return out


def test_decode_datasheet_example(core_module):
    assert core_module.decode_words([0xBE, 0xEF, 0x92]) == ([0xBEEF], True)


def test_decode_multiple_words(core_module):
    reply = frame(core_module, 0x1234, 0xABCD, 0x0001)
    assert core_module.decode_words(reply) == ([0x1234, 0xABCD, 0x0001], True)


def test_decode_accepts_bytes(core_module):
    reply = bytes(frame(core_module, 0xD400))
    assert core_module.decode_words(reply) == ([0xD400], True)


@pytest.mark.parametrize("index", [0, 1, 2])
def test_decode_flags_any_corrupted_byte(core_module, index):
    reply = frame(core_module, 0x1234, 0xABCD)
    reply[index] ^= 0x01
    _, crc_ok = core_module.decode_words(reply)
    assert not crc_ok


def test_decode_flags_corruption_in_a_later_word(core_module):
    reply = frame(core_module, 0x1234, 0xABCD)
    reply[5] ^= 0x01
    words, crc_ok = core_module.decode_words(reply)
    assert not crc_ok
    assert words[0] == 0x1234


def test_decode_empty_reply(core_module):
    assert core_module.decode_words([]) == ([], True)


# --- query output -------------------------------------------------------


def test_format_query_with_estimated_references(core_module):
    text = core_module.format_query(
        voc=105,
        raw=12345.0,
        temperature=25,
        humidity=50.0,
        temp_estimated=True,
        humidity_estimated=True,
        states=(1.5, 2.25),
        calibrating=True,
    )
    assert text == (
        "VOC Index: 105\n"
        "Gas Raw: 12345\n"
        "Temperature: 25.00 C (estimated)\n"
        "Humidity: 50.00 % (estimated)\n"
        "voc_mean: 1.500\n"
        "voc_stddev: 2.250\n"
        "Calibration: Active"
    )


def test_format_query_with_measured_references(core_module):
    text = core_module.format_query(
        voc=88,
        raw=9000.0,
        temperature=31.256,
        humidity=44.4,
        temp_estimated=False,
        humidity_estimated=False,
        states=(0.0, 50.0),
        calibrating=False,
    )
    assert "Temperature: 31.26 C\n" in text
    assert "Humidity: 44.40 %\n" in text
    assert "estimated" not in text
    assert text.endswith("Calibration: Inactive")


def test_format_query_marks_each_reference_independently(core_module):
    text = core_module.format_query(1, 1.0, 20, 40, False, True, (0, 0), True)
    assert "Temperature: 20.00 C\n" in text
    assert "Humidity: 40.00 % (estimated)\n" in text
