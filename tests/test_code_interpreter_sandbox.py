"""Tests for sandboxed code interpreter security."""
from __future__ import annotations

import pytest

from tools.code_interpreter import CodeInterpreterTool, _check_blocked, _exec_sandboxed


@pytest.fixture
def interp():
    return CodeInterpreterTool()


class TestBlockedPatterns:
    def test_import_os_blocked(self):
        assert _check_blocked("import os") != ""

    def test_import_blocked(self):
        assert _check_blocked("from os import path") != ""

    def test_open_blocked(self):
        assert _check_blocked('open("/etc/passwd")') != ""

    def test_exec_blocked(self):
        assert _check_blocked('exec("print(1)")') != ""

    def test_eval_blocked(self):
        assert _check_blocked('eval("1+1")') != ""

    def test_dunder_blocked(self):
        assert _check_blocked("__import__('os')") != ""
        assert _check_blocked("__builtins__") != ""
        assert _check_blocked("__subclasses__") != ""

    def test_subprocess_blocked(self):
        assert _check_blocked("subprocess.run(['ls'])") != ""

    def test_os_dot_blocked(self):
        assert _check_blocked("os.system('ls')") != ""

    def test_safe_code_passes(self):
        assert _check_blocked("x = 1 + 2") == ""
        assert _check_blocked("print('hello')") == ""
        assert _check_blocked("result = sum([1, 2, 3])") == ""

    def test_important_not_blocked(self):
        """'important' contains 'import' as substring but word boundary should prevent match."""
        assert _check_blocked("important_variable = 42") == ""


class TestSandboxedExec:
    def test_basic_math(self):
        result = _exec_sandboxed("result = 2 + 3", {}, timeout=5, max_output=10240)
        assert result["error"] == ""
        assert result["result"] == "5"

    def test_print_capture(self):
        result = _exec_sandboxed("print('hello world')", {}, timeout=5, max_output=10240)
        assert result["error"] == ""
        assert "hello world" in result["stdout"]

    def test_import_blocked(self):
        result = _exec_sandboxed("import os", {}, timeout=5, max_output=10240)
        assert "blocked_operation" in result["error"]

    def test_open_blocked(self):
        result = _exec_sandboxed('f = open("/tmp/test")', {}, timeout=5, max_output=10240)
        assert "blocked_operation" in result["error"]

    def test_exec_nested_blocked(self):
        result = _exec_sandboxed('exec("x = 1")', {}, timeout=5, max_output=10240)
        assert "blocked_operation" in result["error"]

    def test_timeout_path(self):
        """Verify that timeout is enforced by testing the executor logic directly."""
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
        from unittest.mock import patch, MagicMock
        import tools.code_interpreter as ci

        # Mock ThreadPoolExecutor.submit to return a future that times out
        mock_future = MagicMock()
        mock_future.result.side_effect = FutureTimeout("timed out")

        with patch("tools.code_interpreter.ThreadPoolExecutor") as MockExec:
            instance = MockExec.return_value
            instance.submit.return_value = mock_future
            result = ci._exec_sandboxed("x = 1", {}, timeout=1, max_output=10240)
            assert "timeout" in result["error"]

    def test_output_truncated(self):
        code = "print('x' * 100000)"
        result = _exec_sandboxed(code, {}, timeout=5, max_output=100)
        assert len(result["stdout"]) <= 120  # 100 + truncation marker
        assert "truncated" in result["stdout"]

    def test_variables_injected(self):
        result = _exec_sandboxed("result = my_var * 2", {"my_var": 21}, timeout=5, max_output=10240)
        assert result["error"] == ""
        assert result["result"] == "42"

    def test_builtin_functions_available(self):
        code = "result = len([1,2,3]) + max(4,5) + min(6,7)"
        result = _exec_sandboxed(code, {}, timeout=5, max_output=10240)
        assert result["error"] == ""
        assert result["result"] == "14"

    def test_dunder_import_blocked(self):
        result = _exec_sandboxed("__import__('os')", {}, timeout=5, max_output=10240)
        assert "blocked_operation" in result["error"]

    def test_builtins_access_blocked(self):
        result = _exec_sandboxed("x = __builtins__", {}, timeout=5, max_output=10240)
        assert "blocked_operation" in result["error"]


class TestCodeInterpreterTool:
    def test_basic_run(self, interp):
        result = interp.run({"code": "result = 1 + 1"})
        assert result["error"] == ""
        assert result["result"] == "2"

    def test_empty_code(self, interp):
        result = interp.run({"code": ""})
        assert result["error"] == "missing_code"

    def test_no_code_key(self, interp):
        result = interp.run({})
        assert result["error"] == "missing_code"

    def test_import_blocked(self, interp):
        result = interp.run({"code": "import os"})
        assert "blocked_operation" in result["error"]

    def test_safe_list_ops(self, interp):
        code = "data = [3,1,2]; data.sort(); result = data"
        result = interp.run({"code": code})
        assert result["error"] == ""
        assert "1" in result["result"]
