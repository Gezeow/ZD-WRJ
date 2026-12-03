"""Windows 命名互斥量单实例限制。"""

from __future__ import annotations

import sys
import uuid

import pytest

from zdwrj.app.single_instance import acquire_single_instance, release_single_instance

pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="使用 Windows 命名互斥量；其他平台不限制多实例，跳过并说明见交付说明",
)


def test_second_acquire_fails_until_release() -> None:
    name = f"ZDWRJ_Test_{uuid.uuid4().hex}"
    try:
        assert acquire_single_instance(name) is True
        assert acquire_single_instance(name) is False
        release_single_instance()
        assert acquire_single_instance(name) is True
    finally:
        release_single_instance()


def test_release_without_acquire_is_safe() -> None:
    release_single_instance()
    release_single_instance()


def test_release_after_acquire_allows_next_acquire() -> None:
    name = f"ZDWRJ_Test_{uuid.uuid4().hex}"
    try:
        assert acquire_single_instance(name) is True
        release_single_instance()
        assert acquire_single_instance(name) is True
    finally:
        release_single_instance()
