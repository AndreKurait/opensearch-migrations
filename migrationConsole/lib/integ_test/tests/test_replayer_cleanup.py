from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from integ_test import replayer_tests


@pytest.mark.parametrize("admin_endpoint", [None, "https://elasticsearch:9200"])
def test_fixture_cleanup_does_not_change_captured_test_endpoint(monkeypatch, admin_endpoint):
    source = SimpleNamespace(
        endpoint="https://capture-proxy:9200",
        auth_details={"username": "fixture-user", "password": "fixture-secret"},
        allow_insecure=True,
    )
    target = SimpleNamespace(endpoint="https://target:9200")
    replayer = Mock()
    env = SimpleNamespace(source_cluster=source, target_cluster=target, replay=replayer)
    monkeypatch.setattr(replayer_tests, "Context", lambda _: SimpleNamespace(env=env))
    monkeypatch.setattr(pytest, "console_env", None, raising=False)
    monkeypatch.setattr(pytest, "unique_id", None, raising=False)
    check = Mock(return_value=SimpleNamespace(connection_established=True))
    clear = Mock()
    wait = Mock()
    monkeypatch.setattr(replayer_tests, "connection_check", check)
    monkeypatch.setattr(replayer_tests, "clear_cluster", clear)
    monkeypatch.setattr(replayer_tests, "wait_for_service_status", wait)
    options = {
        "--config_file_path": "/fixture/config.yaml",
        "--unique_id": "fixture",
        "--source_admin_endpoint": admin_endpoint,
    }
    request = SimpleNamespace(config=SimpleNamespace(getoption=options.__getitem__))

    replayer_tests.setup_replayer.__wrapped__(request)

    cleanup_source = clear.call_args_list[0].args[0]
    assert cleanup_source.endpoint == (admin_endpoint or source.endpoint)
    assert cleanup_source.auth_details is source.auth_details
    assert cleanup_source.allow_insecure is source.allow_insecure
    assert clear.call_args_list[1].args[0] is target
    assert pytest.console_env.source_cluster is source
    assert source.endpoint == "https://capture-proxy:9200"
    assert check.call_args_list[0].args[0] is source
    replayer.start.assert_called_once_with()
    wait.assert_called_once()
