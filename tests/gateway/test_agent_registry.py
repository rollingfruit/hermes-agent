import json
import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.version_info < (3, 10), reason="Hermes gateway requires Python 3.10+")
if sys.version_info < (3, 10):
    pytest.skip("Hermes gateway requires Python 3.10+", allow_module_level=True)

_MODULE_PATH = Path(__file__).resolve().parents[2] / "gateway" / "agent_registry.py"
_SPEC = importlib.util.spec_from_file_location("agent_registry_under_test", _MODULE_PATH)
agent_registry = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(agent_registry)


def test_get_agent_policy_reads_registry_defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(agent_registry, "_registry_cache", (0.0, {}))
    (tmp_path / "agent_registry.json").write_text(
        json.dumps({
            "bot-1": {
                "provider": "openai",
                "profile": {
                    "role": "qa_tester",
                    "role_tags": ["qa", "测试"],
                    "capabilities": ["Bug 复现"],
                },
                "policy": {
                    "allow_non_owner_dm": True,
                    "reply_in_threads": False,
                },
            },
        }),
        encoding="utf-8",
    )

    policy = agent_registry.get_agent_policy("bot-1")

    assert policy["allow_non_owner_dm"] is True
    assert policy["reply_in_threads"] is False
    assert policy["allow_a2a"] is False
    assert "max_triggers_per_message" not in policy

    profile = agent_registry.get_agent_profile("bot-1")
    assert profile["role"] == "qa_tester"
    assert profile["role_tags"] == ["qa", "测试"]
    assert profile["capabilities"] == ["Bug 复现"]


def test_stop_requests_path_uses_hermes_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    assert agent_registry.stop_requests_path() == tmp_path / ".stop_requests"
