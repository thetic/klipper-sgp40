# Klipper-free SGP40 protocol helpers and measurement state.
#
# Nothing in this module talks to Klipper or to the I2C bus, so it can be
# tested with plain bytes. The driver in __init__.py does the I/O.
#
# Copyright (C) 2022 Adrien Le Masle
# Copyright (C) 2025 Chad Condon
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import math
from struct import unpack_from

from .gia import GasIndexAlgorithm

SGP40_WORD_LEN = 2
MEASURE_RAW_CMD_PREFIX = [0x26, 0x0F]


def generate_crc(data):
    # From SGP40 data sheet
    crc = 0xFF
    for i in range(2):
        crc ^= data[i]
        for _ in range(8):
            if crc & 0x80:
                crc = (crc << 1) ^ 0x31
            else:
                crc = crc << 1
    return crc & 0xFF


def check_crc8(data, crc):
    return crc == generate_crc(data)


def estimate_humidity(temp):
    # Magnus formula for estimating the saturation vapor pressure curve
    a = 17.62
    b = 243.12
    saturation_vapor_pressure = 6.112 * math.exp((a * temp) / (b + temp))
    actual_vapor_pressure = 6.112 * math.exp((a * 25) / (b + 25))
    relative_humidity = (actual_vapor_pressure / saturation_vapor_pressure) * 50
    return max(0, min(100, relative_humidity))


def temperature_to_ticks(temperature):
    ticks = int(round(((temperature + 45) * 65535) / 175)) & 0xFFFF
    data = [(ticks >> 8) & 0xFF, ticks & 0xFF]
    crc = generate_crc(data)

    return data + [crc]


def humidity_to_ticks(humidity):
    ticks = int(round((humidity * 65535) / 100)) & 0xFFFF
    data = [(ticks >> 8) & 0xFF, ticks & 0xFF]
    crc = generate_crc(data)

    return data + [crc]


def build_measure_command(humidity, temperature):
    return (
        MEASURE_RAW_CMD_PREFIX
        + humidity_to_ticks(humidity)
        + temperature_to_ticks(temperature)
    )


def choose_compensation(temperature, humidity):
    """Pick the temperature and humidity to compensate a measurement with.

    Args:
        temperature: Reference temperature in C, or None if there is no
            reference temperature sensor. Assumes 25 C.
        humidity: Reference relative humidity in %, or None if there is no
            reference humidity sensor (or it reports nothing). Estimated
            from the temperature when missing.

    Returns:
        (temperature, humidity)
    """
    if temperature is None:
        temperature = 25
    if humidity is None:
        humidity = estimate_humidity(temperature)
    return temperature, humidity


def is_hot(readings, threshold):
    """Whether any heater is on or above the threshold.

    Args:
        readings: Iterable of (current_temp, target_temp) for each heater.
        threshold: Temperature in C that a heater must rise above.
    """
    return any(target or current > threshold for current, target in readings)


def decode_words(response):
    """Decode a reply made of (2 data bytes + CRC) chunks.

    Returns:
        (words, crc_ok): The 16-bit words, and False if any CRC was wrong.
    """
    chunk_size = SGP40_WORD_LEN + 1
    response = bytearray(response)
    words = []
    crc_ok = True
    for i in range(0, len(response), chunk_size):
        data = response[i : i + SGP40_WORD_LEN]
        if not check_crc8(data, response[i + SGP40_WORD_LEN]):
            crc_ok = False
        words.append(unpack_from(">H", data)[0])
    return words, crc_ok


def format_query(
    voc,
    raw,
    temperature,
    humidity,
    temp_estimated,
    humidity_estimated,
    states,
    calibrating,
):
    response = "VOC Index: %d\nGas Raw: %d" % (voc, raw)

    response += "\nTemperature: %.2f C" % (temperature)
    if temp_estimated:
        response += " (estimated)"

    response += "\nHumidity: %.2f %%" % (humidity)
    if humidity_estimated:
        response += " (estimated)"

    response += "\nvoc_mean: %.3f\nvoc_stddev: %.3f" % states
    response += "\nCalibration: %s" % ("Active" if calibrating else "Inactive")
    return response


class SGP40Core:
    """Measurement state of one sensor, with no I/O.

    One sampling cycle, driven by the caller:

        core.prepare(hot, ref_temp, ref_humidity)
        if core.expects_reply:
            core.handle_reply(<bytes read from the sensor>)
        <write core.next_command() to the sensor>

    If any I/O in the cycle fails, call fail().
    """

    def __init__(self, sampling_interval=1.0, voc_mean=None, voc_stddev=None):
        self.gia = GasIndexAlgorithm(sampling_interval)
        if voc_mean is not None and voc_stddev is not None:
            self.gia.set_states(voc_mean, voc_stddev)
        self.raw = self.voc = self.temp = self.humidity = 0
        # Another SGP40Core whose variance this one must not fall below.
        self.sync_peer = None
        self._measuring = False

    @property
    def sampling_interval(self):
        return self.gia.sampling_interval

    @property
    def expects_reply(self):
        """Whether a measurement is in flight whose result must be read."""
        return self._measuring

    def prepare(self, hot, ref_temp, ref_humidity):
        """Start a cycle.

        Args:
            hot: Whether a configured heater is on or above its threshold.
            ref_temp: Reference temperature in C, or None.
            ref_humidity: Reference relative humidity in %, or None.
        """
        self.gia.calibrating = not hot
        self.temp, self.humidity = choose_compensation(ref_temp, ref_humidity)

    def handle_reply(self, reply):
        """Consume the sensor's reply to the measurement in flight.

        Returns:
            False if the reply had a CRC error.
        """
        words, crc_ok = decode_words(reply)
        if self.sync_peer is not None:
            self.gia.apply_variance_floor(self.sync_peer.gia)
        self.voc = self.gia.process(words[0])
        self.raw = self.gia.raw
        return crc_ok

    def next_command(self):
        """The bytes that start the next measurement."""
        self._measuring = True
        return build_measure_command(self.humidity, self.temp)

    def fail(self):
        """Abandon the measurement in flight after an I/O error."""
        self.temp = self.humidity = 0.0
        self._measuring = False
