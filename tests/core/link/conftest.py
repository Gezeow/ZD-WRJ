from collections.abc import Callable
from pathlib import Path

import pytest
from pymavlink import mavutil
from pymavlink.dialects.v20 import ardupilotmega as mav


@pytest.fixture
def bulk_messages() -> tuple[mav.MAVLink_log_data_message, mav.MAVLink_file_transfer_protocol_message]:
    return (
        mav.MAVLink_log_data_message(1, 0, 1, [42] + [0] * 89),
        mav.MAVLink_file_transfer_protocol_message(0, 1, 1, [99] + [0] * 250),
    )


@pytest.fixture
def replay_tlog() -> Callable[[Path], list[mav.MAVLink_message]]:
    def replay(path: Path) -> list[mav.MAVLink_message]:
        connection = mavutil.mavlink_connection(str(path))
        try:
            return list(iter(connection.recv_match, None))
        finally:
            connection.close()

    return replay
