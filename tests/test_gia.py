import pytest


@pytest.fixture
def gia(gia_module):
    return gia_module.GasIndexAlgorithm()


def settle(gia, raw, samples=3000):
    value = 0
    for _ in range(samples):
        value = gia.process(raw)
    return value


def test_blackout_reports_zero(gia):
    assert gia.process(30000) == 0


def test_constant_signal_settles_near_offset(gia):
    value = settle(gia, 30000)
    assert 90 <= value <= 110


def test_output_stays_in_range_under_extreme_swings(gia):
    settle(gia, 30000)
    for i in range(600):
        raw = 20001 if i % 2 else 52767
        assert 1 <= gia.process(raw) <= 500


def test_lower_raw_means_more_voc(gia):
    baseline = settle(gia, 30000)
    assert settle(gia, 27000, samples=30) > baseline


def test_higher_raw_means_less_voc(gia):
    baseline = settle(gia, 30000)
    assert settle(gia, 33000, samples=30) < baseline


@pytest.mark.parametrize("bad", [0, 65000, 65535])
def test_invalid_raw_is_ignored(gia, bad):
    settle(gia, 30000, samples=100)
    before = gia.raw
    gia.process(bad)
    assert gia.raw == before


@pytest.mark.parametrize(
    ("raw", "expected"), [(20001, 1.0), (20500, 500.0), (64999, 32767.0)]
)
def test_raw_is_offset_and_clamped(gia, raw, expected):
    settle(gia, 30000, samples=100)
    gia.process(raw)
    assert gia.raw == expected


def test_set_states_resumes_learned_baseline(gia_module):
    trained = gia_module.GasIndexAlgorithm()
    settle(trained, 30000)
    resumed = gia_module.GasIndexAlgorithm()
    resumed.set_states(*trained.get_states())
    fresh = gia_module.GasIndexAlgorithm()

    # A fresh instance adopts its first reading as the baseline, so a
    # polluted environment looks normal to it. A resumed one still knows the
    # clean-air baseline and flags the same readings.
    for _ in range(60):
        resumed_index = resumed.process(27000)
        fresh_index = fresh.process(27000)
    assert resumed_index > 150
    assert fresh_index < 120


def test_reset_does_not_repeat_the_blackout(gia):
    # The blackout covers sensor hardware warm-up, not algorithm resets.
    settle(gia, 30000, samples=100)
    gia.reset()
    assert gia.process(30000) > 0


def test_reset_discards_learned_baseline(gia_module):
    kept = gia_module.GasIndexAlgorithm()
    reset = gia_module.GasIndexAlgorithm()
    for gia in (kept, reset):
        settle(gia, 30000)
    reset.reset()
    for _ in range(60):
        kept_index = kept.process(27000)
        reset_index = reset.process(27000)
    # The reset instance adopts 27000 as normal air; the other still sees it
    # as polluted.
    assert kept_index > 150
    assert reset_index < 120


def test_reset_preserves_tuning(gia):
    gia.set_tuning_parameters(100, 6, 6, 120, 40, 200)
    gia.reset()
    assert gia.tuning_parameters["gain_factor"] == 200


def test_default_tuning_parameters(gia):
    assert gia.tuning_parameters == {
        "index_offset": 100,
        "learning_time_offset_hours": 12,
        "learning_time_gain_hours": 12,
        "gating_max_duration_minutes": 180,
        "std_initial": 50,
        "gain_factor": 230,
    }


def test_variance_floor_raises_only_when_lower(gia_module):
    low = gia_module.GasIndexAlgorithm()
    high = gia_module.GasIndexAlgorithm()
    high._mve_std = 120.0

    low.apply_variance_floor(high)
    assert low._mve_std == 120.0

    other = gia_module.GasIndexAlgorithm()
    high.apply_variance_floor(other)
    assert high._mve_std == 120.0
