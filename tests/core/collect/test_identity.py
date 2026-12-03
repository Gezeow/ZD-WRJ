import re

import pytest

from zdwrj.core.collect.identity import identify_airframe
from zdwrj.core.model.enums import Family
from zdwrj.core.model.params import Param
from zdwrj.core.model.vehicle import VehicleInfo


def _params(*pairs):
    return {name: Param(name, value) for name, value in pairs}


@pytest.mark.parametrize("family,names", [
    (Family.ardupilot, ("COMPASS_DEV_ID", "BARO1_DEVID2", "INS_ACC_ID2")),
    (Family.px4, ("CAL_MAG0_ID", "CAL_ACC1_ID", "CAL_GYRO0_ID")),
])
def test_fingerprint_stable_sorted_and_sensitive_to_device_identity(family, names):
    vehicle = VehicleInfo(family=family, board_id=18)
    values = [(name, 2**30 + index) for index, name in enumerate(names)]
    one = identify_airframe(vehicle, _params(*values))
    assert re.fullmatch(r"fp-[0-9a-f]{12}", one.identity)
    assert identify_airframe(vehicle, _params(*reversed(values), ("IGNORED", 8))).identity == one.identity
    assert identify_airframe(vehicle, _params(*values[:-1], (names[-1], 6))).identity != one.identity
    assert vehicle.identity is None


def test_fingerprint_requires_device_parameters_and_uid_takes_priority():
    assert identify_airframe(VehicleInfo(family=Family.px4), _params(("GPS_1_CONFIG", 2))).identity is None
    known = VehicleInfo(family=Family.ardupilot, uid="cafe1234")
    assert identify_airframe(known, _params(("COMPASS_DEV_ID", 7))).identity == known.uid
