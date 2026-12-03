from collections.abc import Callable

from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.link.codec import BULK_PAYLOAD_TYPES, GCS_COMPID, GCS_SYSID, MavCodec


def test_codec_emits_complete_frames_with_ground_station_ids(heartbeat: mav.MAVLink_message) -> None:
    sent: list[bytes] = []
    codec = MavCodec(sent.append)
    codec.mav.send(heartbeat)
    assert len(sent) == 1 and type(sent[0]) is bytes
    decoded, = MavCodec(lambda data: None).parse(sent[0])
    assert (decoded.get_srcSystem(), decoded.get_srcComponent()) == (GCS_SYSID, GCS_COMPID) == (255, 190)
    assert decoded.to_dict() == heartbeat.to_dict()
    assert BULK_PAYLOAD_TYPES == {"FILE_TRANSFER_PROTOCOL", "LOG_DATA"}


def test_codec_keeps_incomplete_bytes_and_exposes_bad_data(
    pack_frame: Callable[..., bytes], heartbeat: mav.MAVLink_message,
) -> None:
    codec = MavCodec(lambda data: None)
    frame = pack_frame(heartbeat, seq=14)
    noise = bytes(range(64))
    assert codec.parse(frame[:7]) == []
    decoded = codec.parse(frame[7:] + noise + frame)
    assert [item.get_seq() for item in decoded if item.get_type() == "HEARTBEAT"] == [14, 14]
    bad = [bytes(item.get_msgbuf()) for item in decoded if item.get_type() == "BAD_DATA"]
    assert b"".join(bad) == noise
