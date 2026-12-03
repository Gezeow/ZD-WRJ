from collections.abc import Iterator
from contextlib import contextmanager

from zdwrj.core.link.connection import Connection
from zdwrj.core.link.discovery import Endpoint, discover, make_probe
from zdwrj.sim.vehicle import SimVehicle


@contextmanager
def running_sim(*, family="ardupilot", armed=False, faults=()) -> Iterator[tuple[SimVehicle, Endpoint]]:
    sim = SimVehicle(family=family, faults=faults)
    sim.set_armed(armed)
    port = sim.serve_tcp("127.0.0.1", 0)
    sim.start()
    try:
        yield sim, Endpoint("tcp", f"127.0.0.1:{port}")
    finally:
        sim.stop()


@contextmanager
def linked_sim(**kwargs) -> Iterator[tuple[SimVehicle, Connection]]:
    with running_sim(**kwargs) as (sim, endpoint):
        result = discover([endpoint], make_probe(), total_timeout=2.5)
        assert result.chosen is not None
        conn = Connection.open(result.chosen)
        try:
            yield sim, conn
        finally:
            conn.close()
