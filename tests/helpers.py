"""Fakes shared by the driver tests."""

import types

import pytest


class FakeReactor:
    NEVER = float("inf")
    NOW = 0.0

    def __init__(self):
        self.now = 100.0
        self.timers = []
        self.updates = []

    def monotonic(self):
        self.now += 0.001
        return self.now

    def pause(self, waketime):
        self.now = max(self.now, waketime)

    def register_timer(self, callback, waketime=None):
        self.timers.append(callback)
        return callback

    def update_timer(self, timer, waketime):
        self.updates.append((timer, waketime))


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
