# Support for SGP40 VOC sensor
#
# Copyright (C) 2022 Adrien Le Masle
# Copyright (C) 2025 Chad Condon
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
from logging import ERROR, WARNING

from .. import bus  # type: ignore
from .core import SGP40_WORD_LEN, SGP40Core, decode_words, format_query, is_hot

SGP40_CHIP_ADDR = 0x59


class _SafeTransferCmd:
    # Wraps i2c_transfer_cmd.send() to raise command_error instead of calling
    # invoke_shutdown() on non-SUCCESS I2C statuses.
    def __init__(self, original_cmd, command_error, mcu, mcu_name, i2c_address):
        self._original_cmd = original_cmd
        self._command_error = command_error
        self._mcu = mcu
        self._mcu_name = mcu_name
        self._i2c_address = i2c_address

    def send(self, data=(), minclock=0, reqclock=0, retry=True):
        if self._mcu.is_fileoutput():
            self._original_cmd.send(data, minclock=minclock, reqclock=reqclock)
            return
        param = self._original_cmd.send(
            data, minclock=minclock, reqclock=reqclock, retry=retry
        )
        status = param["i2c_bus_status"]
        if status == "SUCCESS":
            return param
        raise self._command_error(
            "MCU '%s' I2C request to addr %i reports error %s"
            % (self._mcu_name, self._i2c_address, status)
        )


HEATER_OFF_CMD = [0x36, 0x15]
SELF_TEST_CMD = [0x28, 0x0E]


class SGP40:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.name = config.get_name().split()[-1]
        self.reactor = self.printer.get_reactor()
        self.i2c = bus.MCU_I2C_from_config(
            config, default_addr=SGP40_CHIP_ADDR, default_speed=100000
        )
        self.mcu = self.i2c.get_mcu()
        self.temp_sensor = config.get("ref_temp_sensor", None)
        self.humidity_sensor = config.get("ref_humidity_sensor", None)

        self.heater_names = config.getlist("heater", ("extruder",))
        self.heater_temp = config.getfloat("heater_temp", 75.0)
        self._heaters = []

        self.min_temp = self.max_temp = 0
        self.step_timer = None
        self._ref_sensors = []

        mean = config.getfloat("voc_mean", None)
        stddev = config.getfloat("voc_stddev", None)
        sampling_interval = config.getfloat(
            "sampling_interval", default=1.0, minval=1.0, maxval=10.0
        )
        self._core = SGP40Core(sampling_interval, mean, stddev)

        self._sync_peer_name = config.get("sync_with", None)

        self.printer.add_object("sgp40 " + self.name, self)
        if self.printer.get_start_args().get("debugoutput") is not None:
            return

        self.printer.register_event_handler("klippy:connect", self._handle_connect)
        self.printer.register_event_handler("klippy:ready", self._handle_ready)

        self._register_commands()

    def _register_commands(self):
        gcode = self.printer.lookup_object("gcode")
        gcode.register_mux_command(
            "QUERY_SGP40",
            "SENSOR",
            self.name,
            self.query_gcode,
            desc="Query sensor for the current values",
        )
        gcode.register_mux_command(
            "CALIBRATE_SGP40",
            "SENSOR",
            self.name,
            self.calibrate_gcode,
            desc="Calibrate SGP40",
        )
        gcode.register_mux_command(
            "RESET_SGP40",
            "SENSOR",
            self.name,
            self.reset_gcode,
            desc="Clear calibration settings",
        )

    def query_gcode(self, gcmd):
        gcmd.respond_info(
            format_query(
                self.voc,
                self.raw,
                self.temp,
                self.humidity,
                not self.temp_sensor,
                not self.humidity_sensor,
                self._core.gia.get_states(),
                self._core.gia.calibrating,
            )
        )

    def calibrate_gcode(self, gcmd):
        # Log and report results
        mean, stddev = self._core.gia.get_states()
        gcmd.respond_info(
            "SGP40 parameters: voc_mean=%.3f, voc_stddev=%.3f\n"
            "The SAVE_CONFIG command will update the printer config file\n"
            "with these parameters and restart the printer." % (mean, stddev)
        )

        # Store results for SAVE_CONFIG
        name = "temperature_sensor " + self.name
        configfile = self.printer.lookup_object("configfile")
        configfile.set(name, "voc_mean", "%.3f" % (mean,))
        configfile.set(name, "voc_stddev", "%.3f" % (stddev,))

    def reset_gcode(self, gmcd):
        self._core.gia.reset()

    def _check_ref_sensor(self, name, value=None):
        sensor = self.printer.lookup_object(name)
        # check if sensor has get_status function and
        # get_status has the requested value
        if not hasattr(sensor, "get_status"):
            raise self.printer.config_error("'%s' does not report %s." % (name, value))

        reported = sensor.get_status(self.reactor.monotonic()).keys()
        if value and value not in reported:
            raise self.printer.config_error("'%s' does not report %s." % (name, value))

        if hasattr(sensor, "i2c"):
            self._patch_i2c(sensor.i2c)
            if hasattr(sensor, "sample_timer") and sensor not in self._ref_sensors:
                self._ref_sensors.append(sensor)

    def _handle_connect(self):
        if self._sync_peer_name:
            peer = self.printer.lookup_object("sgp40 " + self._sync_peer_name)
            self._core.sync_peer = peer._core

        if self.temp_sensor:
            self._check_ref_sensor(self.temp_sensor, "temperature")
        if self.humidity_sensor:
            # BME280 does not start reporting humidity until after connection.
            self._check_ref_sensor(self.humidity_sensor)

        self._patch_i2c(self.i2c)
        # Intentionally no try/except: the sensor must respond at startup.
        # Transient NACKs during the measurement loop are handled in
        # _handle_step, but a sensor that is absent or unresponsive at connect
        # time should be a hard failure.
        self._init_sgp40()

        self.reactor.update_timer(self.step_timer, self.reactor.NOW)

    def _patch_i2c(self, i2c):
        # bus.py's i2c_transfer() calls invoke_shutdown() on any non-SUCCESS
        # I2C status, crashing the printer on transient NACK errors.
        #
        # We wrap i2c_transfer_cmd (a plain data attribute) so that its send()
        # raises command_error for non-SUCCESS statuses. The original
        # i2c_transfer() method still runs, but the exception propagates before
        # it can reach invoke_shutdown().  Replacing the cmd object is more
        # reliable than patching the i2c_transfer method because Python method
        # descriptors can prevent instance-attribute method patches from taking
        # effect in some call paths.
        original_cmd = getattr(i2c, "i2c_transfer_cmd", None)
        if original_cmd is None or isinstance(original_cmd, _SafeTransferCmd):
            return  # already patched, or Kalico/post-#7013 firmware (raises command_error natively)
        mcu = i2c.mcu
        i2c.i2c_transfer_cmd = _SafeTransferCmd(
            original_cmd,
            self.printer.command_error,
            mcu,
            mcu.get_name(),
            i2c.i2c_address,
        )

    def _handle_ready(self):
        pheaters = self.printer.lookup_object("heaters")
        self._heaters = [pheaters.lookup_heater(n) for n in self.heater_names]

    def setup_minmax(self, min_temp, max_temp):
        self.min_temp = min_temp
        self.max_temp = max_temp

    def setup_callback(self, cb):
        self._callback = cb

    def get_report_time_delta(self):
        return self._core.sampling_interval

    def _init_sgp40(self):
        self.i2c.i2c_write(HEATER_OFF_CMD)
        self._wait_ms(50)

        # Self test
        self.i2c.i2c_write(SELF_TEST_CMD)
        self._wait_ms(500)
        response = self._read()
        if response[0] != 0xD400:
            self._log(ERROR, "Self test error")

        self.step_timer = self.reactor.register_timer(self._handle_step)

    def _is_hot(self, eventtime):
        return is_hot(
            [heater.get_temp(eventtime) for heater in self._heaters],
            self.heater_temp,
        )

    def _handle_step(self, eventtime):
        hot = self._is_hot(eventtime)

        temp = None
        if self.temp_sensor:
            temp = self.printer.lookup_object("{}".format(self.temp_sensor)).get_status(
                eventtime
            )["temperature"]

        humidity = None
        if self.humidity_sensor:
            humidity = (
                self.printer.lookup_object("{}".format(self.humidity_sensor))
                .get_status(eventtime)
                .get("humidity")
            )
        self._core.prepare(hot, temp, humidity)

        # BME280 sets temp/humidity to 0 and returns reactor.NEVER on I2C error,
        # permanently stopping its sample timer.  Reschedule it so it can recover
        # on its own after a transient NACK without requiring a printer restart.
        for sensor in self._ref_sensors:
            if getattr(sensor, "temp", None) == 0.0:
                self.reactor.update_timer(
                    sensor.sample_timer,
                    self.reactor.monotonic() + self._core.sampling_interval,
                )

        try:
            if self._core.expects_reply:
                params = self.i2c.i2c_read([], SGP40_WORD_LEN + 1)
                if not self._core.handle_reply(params["response"]):
                    self._log(WARNING, "Checksum error on read!")
                self._wait_ms(20)
            self.i2c.i2c_write(self._core.next_command())
        except Exception:
            logging.exception("SGP40 %s: Error during measurement step" % self.name)
            self._core.fail()
            return self.reactor.monotonic() + self._core.sampling_interval * 5

        measured_time = self.reactor.monotonic()
        self._callback(self.mcu.estimated_print_time(measured_time), self.voc)
        return measured_time + self._core.sampling_interval

    def _wait_ms(self, ms):
        self.reactor.pause(self.reactor.monotonic() + ms / 1000)

    def _read(self, count=1):
        reply_len = count * (SGP40_WORD_LEN + 1)
        params = self.i2c.i2c_read([], reply_len)
        words, crc_ok = decode_words(params["response"])
        if not crc_ok:
            self._log(WARNING, "Checksum error on read!")
        return words

    def _log(self, level, msg):
        logging.log(level, "SGP40 %s: %s" % (self.name, msg))

    @property
    def temp(self):
        return self._core.temp

    @property
    def humidity(self):
        return self._core.humidity

    @property
    def raw(self):
        return self._core.raw

    @property
    def voc(self):
        return self._core.voc

    def get_status(self, eventtime):
        return {
            "temperature": self.temp,
            "humidity": self.humidity,
            "gas_raw": self.raw,
            "gas": self.voc,
        }


def load_config(config):
    # Register sensor
    pheaters = config.get_printer().load_object(config, "heaters")
    pheaters.add_sensor_factory("SGP40", SGP40)
