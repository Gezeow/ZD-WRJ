"""应用设置：扫描未知串口、日志级别与自动检查更新。

设置保存在数据目录的 `settings.json`。读取失败（文件损坏、字段类型不对）时
使用默认值并写日志，绝不影响启动。
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path

_logger = logging.getLogger(__name__)

SETTINGS_NAME = "settings.json"

_BOOL_FIELDS = ("scan_unknown_ports", "verbose_logging", "auto_check_update")


@dataclass(slots=True)
class Settings:
    """v0.1 的全部设置项及其默认值（0.x 测试版默认记录详细日志）。"""

    scan_unknown_ports: bool = False
    verbose_logging: bool = True
    auto_check_update: bool = True


def load_settings(data_dir: str | os.PathLike[str]) -> Settings:
    """读取 data_dir 下的 settings.json，缺失、损坏或字段非法时返回默认设置。"""
    path = Path(data_dir) / SETTINGS_NAME
    settings = Settings()
    try:
        with path.open(encoding="utf-8") as file:
            payload = json.load(file)
    except FileNotFoundError:
        return settings
    except (OSError, ValueError, UnicodeDecodeError):
        _logger.warning("settings_unreadable 设置文件无法读取，使用默认设置", exc_info=True, extra={
            "data": {"path": str(path)},
        })
        return settings
    if not isinstance(payload, dict):
        _logger.warning("settings_invalid 设置文件格式错误，使用默认设置", extra={
            "data": {"path": str(path)},
        })
        return settings
    for name in _BOOL_FIELDS:
        if name not in payload:
            continue
        value = payload[name]
        if isinstance(value, bool):
            setattr(settings, name, value)
        else:
            _logger.warning("settings_field_invalid 设置项类型错误，使用默认值", extra={
                "data": {"path": str(path), "field": name, "value": repr(value)},
            })
    return settings


def save_settings(data_dir: str | os.PathLike[str], settings: Settings) -> None:
    """原子保存 settings；失败时只写日志，不抛出异常。"""
    path = Path(data_dir) / SETTINGS_NAME
    temporary = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(asdict(settings), ensure_ascii=False, indent=2) + "\n"
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        _logger.exception("settings_save_failed 保存设置失败", extra={"data": {"path": str(path)}})
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            _logger.debug("settings_temp_cleanup_failed 清理设置临时文件失败", extra={
                "data": {"path": str(temporary)},
            })
