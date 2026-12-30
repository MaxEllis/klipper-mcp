import importlib
import klipper_mcp.server as srv

READ = {name for name, (_, read_only, _) in srv._TOOL_ANNOTATIONS.items() if read_only}


def test_read_only_switch_registers_no_tool_that_changes_the_printer(monkeypatch):
    try:
        monkeypatch.setenv("KLIPPER_MCP_READ_ONLY", "1")
        importlib.reload(srv)
        assert set(srv.mcp._tool_manager._tools) == READ | {"emergency_stop", "record_verdict"}
    finally:
        monkeypatch.delenv("KLIPPER_MCP_READ_ONLY")
        importlib.reload(srv)
    assert "send_gcode" in srv.mcp._tool_manager._tools


def test_read_only_switch_is_off_for_other_values(monkeypatch):
    try:
        monkeypatch.setenv("KLIPPER_MCP_READ_ONLY", "0")
        importlib.reload(srv)
        assert set(srv.mcp._tool_manager._tools) == set(srv._TOOL_ANNOTATIONS)
    finally:
        monkeypatch.delenv("KLIPPER_MCP_READ_ONLY")
        importlib.reload(srv)
