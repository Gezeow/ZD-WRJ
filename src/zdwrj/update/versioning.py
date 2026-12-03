"""语义化版本解析与比较，不引入 packaging 等新依赖。

支持的形式：`1`、`1.2`、`1.2.3`、可选前缀 `v`，以及预发布后缀
`0.1.0.dev0`、`1.2.3-rc.2`、`1.2.3rc1`、`1.2.3-beta` 等。核心版本号
不足三段时按 0 补齐，因此 `1.2` 与 `1.2.0` 相等。

预发布顺序为 dev < alpha < beta < pre/rc < 正式版，所以
`0.1.0.dev0` 低于 `0.1.0`。
"""

from __future__ import annotations

import re

_VERSION_PATTERN = re.compile(
    r"^[vV]?"
    r"(?P<major>\d+)"
    r"(?:\.(?P<minor>\d+))?"
    r"(?:\.(?P<patch>\d+))?"
    r"(?:(?:[.\-_]?)(?P<stage>dev|alpha|a|beta|b|rc|c|pre|preview)(?:[.\-_]?)(?P<number>\d+)?)?"
    r"$",
    re.IGNORECASE,
)
# 预发布阶段排序；正式版排在所有预发布之后。
_STAGE_RANK = {
    "dev": 0,
    "alpha": 1,
    "a": 1,
    "beta": 2,
    "b": 2,
    "pre": 3,
    "preview": 3,
    "rc": 3,
    "c": 3,
}
_RELEASE_RANK = 4


def parse_version(text: str) -> tuple[int, int, int, int, int]:
    """把版本字符串解析成可比较的元组。

    返回 `(主版本, 次版本, 修订号, 阶段序号, 阶段数字)`；阶段序号中
    dev 为 0、alpha 为 1、beta 为 2、pre/rc 为 3、正式版为 4。
    参数 text 为版本字符串（可有前缀 v）。无法解析时抛出 ValueError。
    """
    if not isinstance(text, str):
        raise ValueError(f"版本号必须是字符串：{text!r}")
    candidate = text.strip()
    # 忽略构建元数据，例如 1.2.3+build7。
    candidate = candidate.split("+", 1)[0]
    match = _VERSION_PATTERN.fullmatch(candidate)
    if match is None:
        raise ValueError(f"无效的版本号：{text!r}")
    major = int(match.group("major"))
    minor = int(match.group("minor") or 0)
    patch = int(match.group("patch") or 0)
    stage = match.group("stage")
    if stage is None:
        rank, number = _RELEASE_RANK, 0
    else:
        rank = _STAGE_RANK[stage.lower()]
        number = int(match.group("number") or 0)
    return major, minor, patch, rank, number


def is_newer(remote: str, current: str) -> bool:
    """判断 remote 是否比 current 新。任一版本无法解析时抛出 ValueError。"""
    return parse_version(remote) > parse_version(current)
