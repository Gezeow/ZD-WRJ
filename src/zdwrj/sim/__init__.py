"""ZD-WRJ 模拟飞机（测试与演示工具）。

模拟飞机说 MAVLink，可被诊断软件发现、识别、读参数、读日志列表，并支持在
运行中注入故障。它不属于诊断软件的一部分；**诊断软件的任何代码都不得导入
`zdwrj.sim`**。可通过命令行启动：

    python -m zdwrj.sim --family ardupilot --tcp 5760
"""

from .faults import FAULT_NAMES, FaultSet
from .vehicle import SimVehicle

__all__ = ["FAULT_NAMES", "FaultSet", "SimVehicle"]
