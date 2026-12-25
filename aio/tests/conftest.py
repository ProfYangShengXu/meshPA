from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.main import build_gateway  # noqa: E402


@pytest.fixture(scope="session")
def gateway(tmp_path_factory):
    # 评审 §5.2「测试流量与真实流量隔离」：测试用临时 gaps 库，
    # 不往 data/gaps.db 里写 search_miss / call_failed。
    gaps = tmp_path_factory.mktemp("gaps") / "gaps.db"
    return build_gateway(gaps_path=gaps)


@pytest.fixture(scope="session")
def project_root() -> Path:
    return ROOT
