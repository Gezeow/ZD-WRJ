import numpy as np
import pytest

from zdwrj.core.model.enums import Source
from zdwrj.core.model.signal import Signal, SignalBuilder, parse_signal_name, signal_name


@pytest.mark.parametrize(
    ("name", "parts"),
    [
        ("battery.voltage[0]", ("battery", "voltage", 0)),
        ("imu.accel_x[1]", ("imu", "accel_x", 1)),
        ("motor.output[12]", ("motor", "output", 12)),
        ("battery.cell_voltage_3[2]", ("battery", "cell_voltage_3", 2)),
        ("rc.ch_10[0]", ("rc", "ch_10", 0)),
        ("link.heartbeat_interval[0]", ("link", "heartbeat_interval", 0)),
    ],
)
def test_signal_name_roundtrip(name: str, parts: tuple[str, str, int]) -> None:
    assert parse_signal_name(name) == parts
    assert signal_name(*parts) == name


@pytest.mark.parametrize(
    "name",
    ["imu.accel_x", "IMU.accel_x[0]", "imu.accel-x[0]", "imu.[0]", ".accel_x[0]",
     "imu.accel_x[-1]", "imu.accel_x[1.5]", "imu.accel_x[]", "imu.accel_x[0]\n"],
)
def test_invalid_signal_name(name: str) -> None:
    with pytest.raises(ValueError, match="信号名"):
        parse_signal_name(name)


def test_signal_name_default_instance_and_validation() -> None:
    assert signal_name("baro", "pressure") == "baro.pressure[0]"
    with pytest.raises(ValueError, match="信号名"):
        signal_name("baro", "pressure", -1)


def test_signal_keeps_finite_pairs_and_stably_sorts_by_time() -> None:
    signal = Signal(
        "imu.accel_x[0]", "m/s²", [3, 1, 1, np.nan, 2, np.inf, 0, -np.inf],
        [30, 10, 11, 99, np.nan, 99, -np.inf, 99], Source.ulog, "accel_x",
    )
    np.testing.assert_array_equal(signal.t, [1, 1, 3])
    np.testing.assert_array_equal(signal.v, [10, 11, 30])
    assert len(signal) == 3
    assert signal.t.dtype == signal.v.dtype == np.dtype(np.float64)
    assert signal.t.ndim == signal.v.ndim == 1


def test_signal_rejects_different_lengths() -> None:
    with pytest.raises(ValueError, match="长度"):
        Signal("gps.speed[0]", "m/s", [0, 1], [2], Source.live)


def test_signal_normalizes_array_inputs_to_one_dimension() -> None:
    signal = Signal("gps.speed[0]", "m/s", [[0], [1]], [[2, 3]], Source.live)
    np.testing.assert_array_equal(signal.t, [0, 1])
    np.testing.assert_array_equal(signal.v, [2, 3])


def test_window_includes_both_boundaries_and_preserves_metadata() -> None:
    signal = Signal("baro.pressure[0]", "Pa", [0, 1, 1, 2, 3], [10, 20, 21, 30, 40], Source.tlog, "press_abs")
    window = signal.window(1, 2)
    assert window is not signal
    assert window == Signal(signal.name, signal.unit, [1, 1, 2], [20, 21, 30], signal.source, signal.raw_field)
    assert len(signal.window(2.1, 2.9)) == 0


def test_signal_builder_ignores_missing_and_non_finite_samples() -> None:
    builder = SignalBuilder("battery.voltage[0]", "V", Source.live, "voltage_battery")
    for t, v in [(2, 12), (3, None), (4, np.nan), (5, np.inf), (6, -np.inf), (np.nan, 13), (1, 11)]:
        builder.add(t, v)
    signal = builder.build()
    assert signal == Signal("battery.voltage[0]", "V", [1, 2], [11, 12], Source.live, "voltage_battery")
