"""模拟飞机测试的公共夹具。"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

import _simhelp
from zdwrj.sim.vehicle import SimVehicle


@pytest.fixture
def sim_factory() -> Iterator[Callable[..., tuple[SimVehicle, int | None]]]:
    """返回创建并启动模拟飞机的工厂，测试结束时统一停止。"""
    vehicles: list[SimVehicle] = []

    def make(
        *,
        family: str = "ardupilot",
        faults: object = None,
        armed: bool = False,
        seed: int = 0,
        tcp: bool = True,
        udp_port: int | None = None,
        version_response: str = "both",
    ) -> tuple[SimVehicle, int | None]:
        vehicle = SimVehicle(
            family=family, seed=seed, faults=faults, version_response=version_response,  # type: ignore[arg-type]
        )
        if armed:
            vehicle.set_armed(True)
        port = vehicle.serve_tcp(port=0) if tcp else None
        if udp_port is not None:
            vehicle.send_udp("127.0.0.1", udp_port)
        vehicle.start()
        vehicles.append(vehicle)
        return vehicle, port

    yield make
    for vehicle in vehicles:
        vehicle.stop()


@pytest.fixture
def tcp_sim(sim_factory) -> tuple[SimVehicle, int]:
    """返回一架通过 TCP 提供服务的模拟飞机及其端口。"""
    vehicle, port = sim_factory()
    assert port is not None
    return vehicle, port


@pytest.fixture
def raw_link(tcp_sim: tuple[SimVehicle, int]) -> Iterator[_simhelp.RawLink]:
    """返回直连模拟飞机的原始 MAVLink 测试客户端。"""
    _, port = tcp_sim
    link = _simhelp.RawLink(port)
    yield link
    link.close()
