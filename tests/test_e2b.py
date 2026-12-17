"""The E2B adapter stays optional. Set MINI_MLOP_TEST_E2B_KEY for the live contract test."""

import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mini_mlop_server import agent, sandbox
from mini_mlop_server.secretbox import is_encrypted


def test_e2b_settings_use_a_separate_encrypted_key(api, server):
    secret = "example-e2b-credential-for-tests"
    _, body = api.request("PUT", "/api/agent/config", {"sandbox": {
        "provider": "e2b", "e2b_api_key": secret, "template": "analysis",
    }})
    assert secret not in json.dumps(body)
    assert is_encrypted(server.store.get_setting("agent")["sandbox"]["e2b_api_key"])
    fields = next(s for s in body["sandboxes"] if s["id"] == "e2b")["fields"]
    assert [f["name"] for f in fields if f["secret"]] == ["e2b_api_key"]
    api.request("PUT", "/api/agent/config", {"sandbox": {"provider": "http", "token": "other-key"}})
    api.request("PUT", "/api/agent/config", {"sandbox": {"provider": "e2b"}})
    config = agent.load_config(server.store)["sandbox"]
    assert config["e2b_api_key"] == secret
    assert config["token"] == "other-key"


def test_e2b_checks_inputs_before_importing_sdk(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", None)
    with pytest.raises(sandbox.SandboxError, match="invalid input file"):
        sandbox.make({"provider": "e2b"}).run("", {"main.py": b""})
    with pytest.raises(sandbox.SandboxError, match="set an E2B API key"):
        sandbox.make({"provider": "e2b"}).run("")
    with pytest.raises(sandbox.SandboxError, match=r"mini-mlop\[e2b\]"):
        sandbox.make({"provider": "e2b", "e2b_api_key": "fixture"}).run("")


def test_e2b_teardown_on_transport_failure(monkeypatch):
    vm = Mock()
    sdk = SimpleNamespace(Sandbox=Mock(), CommandExitException=RuntimeError, TimeoutException=TimeoutError)
    sdk.Sandbox.create.return_value = vm
    vm.files.write_files.side_effect = OSError("fixture-key")
    monkeypatch.setitem(sys.modules, "e2b", sdk)
    box = sandbox.make({"provider": "e2b", "e2b_api_key": "fixture-key"})
    with pytest.raises(sandbox.SandboxError, match="could not complete") as exc:
        box.run("print(1)")
    assert "fixture-key" not in str(exc.value)
    assert sdk.Sandbox.create.call_args.kwargs["allow_internet_access"] is False
    vm.kill.assert_called_once()


@pytest.mark.skipif(not os.environ.get("MINI_MLOP_TEST_E2B_KEY"), reason="requires a real E2B deployment")
def test_e2b_live_csv_errors_and_timeout():
    box = sandbox.make({
        "provider": "e2b", "e2b_api_key": os.environ["MINI_MLOP_TEST_E2B_KEY"],
        "template": os.environ.get("MINI_MLOP_TEST_E2B_TEMPLATE"),
    })
    result = box.run("import csv\nprint(sum(int(r['n']) for r in csv.DictReader(open('data.csv'))))",
                     {"data.csv": b"n\n3\n4\n"})
    assert result["stdout"] == "7\n" and result["exit_code"] == 0 and not result["timed_out"]
    result = box.run("import sys\nsys.stderr.buffer.write(bytes([255]))\nsys.exit(7)")
    assert result["stderr"] == "\ufffd" and result["exit_code"] == 7 and not result["timed_out"]
    result = box.run("import time\nprint('partial', flush=True)\ntime.sleep(10)", timeout=1)
    assert result["stdout"] == "partial\n" and result["timed_out"] and result["exit_code"] is None
