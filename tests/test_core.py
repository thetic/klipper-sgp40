"""SGP40Core driven with real bytes: no I/O, no fakes."""

import csv
from pathlib import Path

import pytest

DATA = Path(__file__).parent / "data"
DATASHEET_DEFAULT = [0x26, 0x0F, 0x80, 0x00, 0xA2, 0x66, 0x66, 0x93]


@pytest.fixture
def frame(core_module):
    def make(*words):
        out = []
        for word in words:
            data = [word >> 8, word & 0xFF]
            out += data + [core_module.generate_crc(data)]
        return out

    return make


@pytest.fixture
def core(core_module):
    return core_module.SGP40Core()


def cycle(core, raw, frame, hot=False, ref_temp=None, ref_humidity=None):
    """One sampling cycle as the driver runs it. Returns the command."""
    core.prepare(hot, ref_temp, ref_humidity)
    if core.expects_reply:
        core.handle_reply(frame(raw))
    return core.next_command()


# --- the first cycle ----------------------------------------------------


def test_nothing_is_in_flight_before_the_first_command(core):
    assert not core.expects_reply


def test_first_command_uses_default_compensation(core):
    core.prepare(False, None, None)
    assert core.next_command() == DATASHEET_DEFAULT
    assert (core.temp, core.humidity) == (25, 50)


def test_command_carries_reference_values(core_module, core):
    core.prepare(False, 40.0, 20.0)
    command = core.next_command()
    assert command[2:5] == core_module.humidity_to_ticks(20.0)
    assert command[5:8] == core_module.temperature_to_ticks(40.0)


def test_humidity_is_estimated_when_only_temperature_is_known(core_module, core):
    core.prepare(False, 40.0, None)
    assert core.humidity == core_module.estimate_humidity(40.0)


def test_a_measurement_is_in_flight_after_a_command(core):
    core.prepare(False, None, None)
    core.next_command()
    assert core.expects_reply


# --- steady state -------------------------------------------------------


def test_replies_produce_a_voc_index(core, frame):
    for _ in range(80):
        cycle(core, 30000, frame)
    assert core.raw == 10000
    assert 1 <= core.voc <= 500


def test_index_reports_zero_during_the_blackout(core, frame):
    cycle(core, 30000, frame)
    cycle(core, 30000, frame)
    assert core.voc == 0


def test_bytes_to_index_matches_the_algorithm(core_module, frame):
    # The whole byte -> word -> index path must equal feeding the algorithm
    # the same raw values directly. The first cycle only starts a measurement,
    # so there is no reply to process until the second.
    with open(DATA / "voc_float.csv", newline="") as f:
        raws = [int(raw) for raw, _ in csv.reader(f)]
    core = core_module.SGP40Core()
    direct = core_module.GasIndexAlgorithm()
    cycle(core, raws[0], frame)
    assert core.voc == 0
    for raw in raws[1:]:
        cycle(core, raw, frame)
        assert core.voc == direct.process(raw)


def test_lower_raw_signal_raises_the_index(core, frame):
    for _ in range(200):
        cycle(core, 30000, frame)
    baseline = core.voc
    for _ in range(20):
        cycle(core, 26000, frame)
    assert core.voc > baseline


# --- calibration gating -------------------------------------------------


def test_calibration_runs_only_while_cold(core, frame):
    cycle(core, 30000, frame, hot=True)
    assert core.gia.calibrating is False
    cycle(core, 30000, frame, hot=False)
    assert core.gia.calibrating is True


# --- bad replies --------------------------------------------------------


def test_clean_reply_reports_crc_ok(core, frame):
    core.prepare(False, None, None)
    core.next_command()
    assert core.handle_reply(frame(30000)) is True


def test_corrupted_reply_reports_a_crc_error(core, frame):
    core.prepare(False, None, None)
    core.next_command()
    reply = frame(30000)
    reply[2] ^= 0xFF
    assert core.handle_reply(reply) is False


# --- recovery -----------------------------------------------------------


def test_failure_zeroes_compensation_and_drops_the_measurement(core, frame):
    cycle(core, 30000, frame)
    assert core.expects_reply
    core.fail()
    assert not core.expects_reply
    assert (core.temp, core.humidity) == (0.0, 0.0)


def test_after_a_failure_the_next_cycle_starts_fresh(core, frame):
    for _ in range(60):
        cycle(core, 30000, frame)
    voc = core.voc
    core.fail()

    # No reply is expected, so nothing stale is consumed; a command goes out.
    core.prepare(False, None, None)
    assert not core.expects_reply
    assert core.next_command() == DATASHEET_DEFAULT
    assert core.voc == voc  # the last good index is kept


def test_learning_continues_after_a_failure(core, frame):
    for _ in range(60):
        cycle(core, 30000, frame)
    core.fail()
    for _ in range(60):
        cycle(core, 30000, frame)
    assert core.raw == 10000
    assert core.voc > 0


def test_failure_at_every_step_never_leaves_a_stale_measurement(core, frame):
    for i in range(40):
        cycle(core, 30000, frame)
        if i % 3 == 0:
            core.fail()
            assert not core.expects_reply


# --- saved baseline -----------------------------------------------------


def test_saved_baseline_is_restored(core_module):
    core = core_module.SGP40Core(voc_mean=12.5, voc_stddev=77.0)
    assert core.gia.get_states() == pytest.approx((12.5, 77.0))


@pytest.mark.parametrize("kwargs", [{"voc_mean": 12.5}, {"voc_stddev": 77.0}, {}])
def test_a_partial_baseline_is_ignored(core_module, kwargs):
    core = core_module.SGP40Core(**kwargs)
    assert core.gia.get_states() == core_module.GasIndexAlgorithm().get_states()


def test_sampling_interval_is_passed_to_the_algorithm(core_module):
    assert core_module.SGP40Core(sampling_interval=4.0).sampling_interval == 4.0


# --- paired sensors -----------------------------------------------------


def noisy(core, frame, cycles=800):
    for i in range(cycles):
        cycle(core, 25000 if i % 2 else 35000, frame)


def steady(core, frame, cycles=800):
    for _ in range(cycles):
        cycle(core, 30000, frame)


def test_sync_peer_raises_the_variance_floor(core_module, frame):
    quiet = core_module.SGP40Core()
    loud = core_module.SGP40Core()
    steady(quiet, frame)
    noisy(loud, frame)
    assert quiet.gia.get_states()[1] < loud.gia.get_states()[1]

    before = quiet.gia.get_states()[1]
    quiet.sync_peer = loud
    cycle(quiet, 30000, frame)
    cycle(quiet, 30000, frame)
    # Raised to the peer's level (the algorithm then nudges it slightly).
    assert quiet.gia.get_states()[1] > before * 2
    assert quiet.gia.get_states()[1] == pytest.approx(
        loud.gia.get_states()[1], rel=1e-3
    )


def test_without_a_peer_variance_stays_independent(core_module, frame):
    quiet = core_module.SGP40Core()
    loud = core_module.SGP40Core()
    steady(quiet, frame)
    noisy(loud, frame)
    cycle(quiet, 30000, frame)
    cycle(quiet, 30000, frame)
    assert quiet.gia.get_states()[1] < loud.gia.get_states()[1]


def test_peer_is_not_changed_by_syncing(core_module, frame):
    quiet = core_module.SGP40Core()
    loud = core_module.SGP40Core()
    steady(quiet, frame)
    noisy(loud, frame)
    before = loud.gia.get_states()
    quiet.sync_peer = loud
    cycle(quiet, 30000, frame)
    cycle(quiet, 30000, frame)
    assert loud.gia.get_states() == before


def test_variance_floor_is_applied_before_the_reading_is_processed(core_module, frame):
    synced = core_module.SGP40Core()
    manual = core_module.SGP40Core()
    loud = core_module.SGP40Core()
    for core in (synced, manual):
        steady(core, frame)
    noisy(loud, frame)

    synced.sync_peer = loud
    cycle(synced, 31000, frame)

    manual.prepare(False, None, None)
    manual.gia.apply_variance_floor(loud.gia)
    expected = manual.gia.process(31000)
    assert synced.voc == expected
    assert synced.gia.get_states() == pytest.approx(manual.gia.get_states())
