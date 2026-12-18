"""Test harness.

The module does ``from .. import bus``, which only resolves inside Klipper's
``klippy/extras`` package. Load it under a fake parent package with an empty
``bus`` module so its pure functions and the gas index algorithm can be
tested without Klipper. Nothing that touches Klipper's API is tested here.
"""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "klipper_sgp40"
PARENT = "fake_extras"


class FakeBus(types.ModuleType):
    """Placeholder so ``from .. import bus`` resolves; nothing here is used."""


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


@pytest.fixture(scope="session")
def core_module(sgp40_module):
    return sys.modules[PARENT + ".klipper_sgp40.core"]
