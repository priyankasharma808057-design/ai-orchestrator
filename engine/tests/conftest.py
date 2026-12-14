import asyncio
import sys
from pathlib import Path

import pytest

ENGINE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ENGINE_DIR))

from core.approvals import ApprovalBroker  # noqa: E402
from core.config import Paths  # noqa: E402


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(tmp_path / "app")
    p.ensure()
    return p


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("print('hi')\n")
    (root / "README.md").write_text("# demo\n")
    return root


def auto_broker(answer: bool, seen: list | None = None) -> ApprovalBroker:
    """A broker whose 'UI' answers every request immediately with `answer`."""
    holder: dict = {}

    async def publish(msg: dict) -> None:
        if seen is not None:
            seen.append(msg)
        if msg["type"] == "approval.request":
            asyncio.get_running_loop().call_soon(holder["b"].resolve, msg["approval"]["id"], answer)

    broker = ApprovalBroker(publish, timeout=5)
    holder["b"] = broker
    return broker
