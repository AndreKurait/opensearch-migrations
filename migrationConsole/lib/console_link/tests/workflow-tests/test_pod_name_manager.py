from unittest.mock import MagicMock

import pytest
from textual.app import App

from console_link.workflow.tui.pod_name_manager import PodNameManager


@pytest.mark.asyncio
async def test_pod_lookup_result_does_not_update_a_stopped_app():
    app = App()
    app.current_run_id = "run-1"
    app.update_pod_status = MagicMock()
    app._update_dynamic_bindings = MagicMock()
    manager = PodNameManager(app, MagicMock(), "workflow", "namespace")
    manager._is_dirty = False

    async with app.run_test():
        manager._finalize_resolve({"node-1": "pod-1"}, "run-1")
        app.update_pod_status.assert_called_once()
        assert manager.get_name("node-1") == "pod-1"

    app.update_pod_status.reset_mock()
    app._update_dynamic_bindings.reset_mock()
    # A queued thread result can reach the main thread after widgets unmount.
    manager._finalize_resolve({"node-2": "pod-2"}, "run-1")
    app.update_pod_status.assert_not_called()
    app._update_dynamic_bindings.assert_not_called()
    assert manager.get_name("node-2") is None
