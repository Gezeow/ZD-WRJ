from zdwrj.core.model.enums import Family
from zdwrj.core.model.params import Param, apply_param_map


def test_ardupilot_param_map_prefers_first_candidate() -> None:
    expected = {
        "FS_EKF_THRESH": "fs.ekf_thresh",
        "MOT_SPIN_ARM": "motor.spin_arm",
        "FRAME_CLASS": "frame.class",
        "GPS_TYPE": "gps.type",
        "BATT_MONITOR": "batt.monitor",
        "LOG_DISARMED": "log.disarmed",
    }
    params = {"GPS1_TYPE": Param("GPS1_TYPE", 42)}
    params.update({name: Param(name, index) for index, name in enumerate(expected)})
    original_values = {name: param.value for name, param in params.items()}
    apply_param_map(params, Family.ardupilot)

    assert {name: params[name].unified for name in expected} == expected
    assert params["GPS1_TYPE"].unified is None
    assert {name: param.value for name, param in params.items()} == original_values


def test_ardupilot_param_map_falls_back_and_reselects_when_retried() -> None:
    params = {"GPS1_TYPE": Param("GPS1_TYPE", 17)}
    apply_param_map(params, Family.ardupilot)
    assert params["GPS1_TYPE"].unified == "gps.type"

    params["GPS_TYPE"] = Param("GPS_TYPE", 11)
    apply_param_map(params, Family.ardupilot)
    assert params["GPS_TYPE"].unified == "gps.type"
    assert params["GPS1_TYPE"].unified is None


def test_px4_param_map_preserves_original_values_and_omits_motor_spin_arm() -> None:
    expected = {
        "CA_AIRFRAME": "frame.class",
        "GPS_1_CONFIG": "gps.type",
        "BAT1_SOURCE": "batt.monitor",
        "SDLOG_MODE": "log.disarmed",
    }
    params = {name: Param(name, index) for index, name in enumerate(expected)}
    params["PWM_MAIN_MIN1"] = Param("PWM_MAIN_MIN1", 1100)
    params["PWM_MAIN_MIN"] = Param("PWM_MAIN_MIN", 1000)
    original_values = {name: param.value for name, param in params.items()}
    apply_param_map(params, Family.px4)

    assert {name: params[name].unified for name in expected} == expected
    assert params["PWM_MAIN_MIN1"].unified is params["PWM_MAIN_MIN"].unified is None
    assert {name: param.value for name, param in params.items()} == original_values


def test_generic_param_map_leaves_params_as_given() -> None:
    param = Param("GPS_TYPE", 1, "现有统一名")
    apply_param_map({param.raw_name: param}, Family.generic)
    assert param == Param("GPS_TYPE", 1, "现有统一名")
