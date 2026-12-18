"""Test harness.

The module does ``from .. import bus``, which only resolves inside Klipper's
``klippy/extras`` package. Load it under a fake parent package with a stub
``bus`` so it can be imported and exercised without Klipper.
"""

import importlib.util
import sys
import types
from pathlib import Path

import pytest
from helpers import make_sensor  # noqa: F401  (fixture)

SRC = Path(__file__).resolve().parent.parent / "src" / "klipper_sgp40"
PARENT = "fake_extras"


class FakeI2C:
    """Records writes and replays queued read responses."""

    def __init__(self, mcu=None, bus="i2c0", speed=100000):
        self.mcu = mcu
        self.bus = bus
        self.speed = speed
        self.writes = []
        self.responses = []

    def get_mcu(self):
        return self.mcu

    def i2c_write(self, data, **kwargs):
        self.writes.append(list(data))

    def i2c_read(self, write, read_len, **kwargs):
        response = self.responses.pop(0)
        assert len(response) == read_len
        return {"response": list(response)}


class FakeMCU:
    def estimated_print_time(self, eventtime):
        return eventtime

    def is_fileoutput(self):
        return False


class FakeBus(types.ModuleType):
    MCU_I2C = FakeI2C

    @staticmethod
    def MCU_I2C_from_config(config, default_addr, default_speed):  # noqa: N802
        return FakeI2C(FakeMCU(), speed=default_speed)


def _load():
    parent = types.ModuleType(PARENT)
    parent.__path__ = []
    bus = FakeBus(PARENT + ".bus")
    vars(parent)["bus"] = bus
    sys.modules[PARENT] = parent
    sys.modules[PARENT + ".bus"] = bus

    name = PARENT + ".klipper_sgp40"
    spec = importlib.util.spec_from_file_location(
        name, SRC / "__init__.py", submodule_search_locations=[str(SRC)]
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def sgp40_module():
    return _load()


@pytest.fixture(scope="session")
def gia_module(sgp40_module):
    return sys.modules[PARENT + ".klipper_sgp40.gia"]
