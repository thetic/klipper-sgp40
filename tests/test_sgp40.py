"""Pure helpers from the driver: CRC, tick conversion, humidity estimate."""

import pytest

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
