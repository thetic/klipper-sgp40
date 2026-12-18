"""Conformance against Sensirion's reference gas index algorithm (VOC).

The vectors are Sensirion's own (see data/README.md). The first ``BLACKOUT``
samples must report 0, and every later sample must match to within one index
point.
"""

import csv
from pathlib import Path

import pytest

VECTORS = Path(__file__).parent / "data" / "voc.csv"
BLACKOUT = 46  # reference reports 0 while uptime <= 45 s, i.e. 46 samples


@pytest.fixture(scope="module")
def vectors():
    with open(VECTORS, newline="") as f:
        return [(int(raw), int(index)) for raw, index in csv.reader(f)]


def test_vectors_are_loaded(vectors):
    assert len(vectors) == 600
    assert sum(1 for _, index in vectors if index == 0) == BLACKOUT


def test_constant_signal_reaches_index_100(gia_module):
    # Same check as Sensirion's own test suite.
    gia = gia_module.GasIndexAlgorithm()
    for _ in range(201):
        gia.process(1337)
    assert gia.process(1337) == 100


@pytest.mark.xfail(
    strict=True,
    reason="gia.py uses a 5 s initial blackout; the reference uses 45 s",
)
def test_initial_blackout_matches_reference(gia_module, vectors):
    gia = gia_module.GasIndexAlgorithm()
    outputs = [gia.process(raw) for raw, _ in vectors[: BLACKOUT + 1]]
    assert outputs[:BLACKOUT] == [0] * BLACKOUT
    assert outputs[BLACKOUT] > 0


@pytest.mark.xfail(
    strict=True,
    reason="gia.py uses a 5 s initial blackout; the reference uses 45 s",
)
def test_matches_reference_vectors(gia_module, vectors):
    gia = gia_module.GasIndexAlgorithm()
    worst = max(abs(gia.process(raw) - expected) for raw, expected in vectors)
    assert worst <= 1
