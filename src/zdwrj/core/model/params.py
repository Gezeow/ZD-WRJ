"""飞控参数和统一名映射。"""

from dataclasses import dataclass
from importlib.resources import files

import yaml

from .enums import Family


@dataclass(slots=True)
class Param:
    """记录原始名 raw_name、保留飞控原单位的值 value、可空的统一名 unified。"""

    raw_name: str
    value: float
    unified: str | None = None


def apply_param_map(params: dict[str, Param], family: Family) -> None:
    """按飞控家族 family 为参数表 params 就地填写统一名，保留原数值。

    每个统一名选取按配置顺序存在的第一个原始名。不返回值。
    读取映射失败时抛出 OSError 或 yaml.YAMLError。
    """
    resource = files("zdwrj.profiles").joinpath("param_map.yaml")
    with resource.open(encoding="utf-8") as profile:
        mappings: dict[str, dict[str, list[str]]] = yaml.safe_load(profile)

    for unified, candidates in mappings.get(family.value, {}).items():
        matches = [params[name] for name in candidates if name in params]
        if matches:
            matches[0].unified = unified
            for other in matches[1:]:
                if other.unified == unified:
                    other.unified = None
