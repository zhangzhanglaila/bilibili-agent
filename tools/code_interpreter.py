"""Sandboxed code interpreter for safe Python code execution.

Supports two execution paths:
1. LangChain PythonAstREPLTool (preferred, AST-level safety)
2. Restricted exec fallback (builtins sandbox + dangerous pattern blocking)
"""
from __future__ import annotations

import contextlib
import io
import re
import traceback
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from typing import Any, Dict

# Restricted builtins: only safe functions, no access to os/sys/import/open/exec/eval
SAFE_BUILTINS: dict[str, Any] = {
    "print": print, "len": len, "range": range, "str": str,
    "int": int, "float": float, "list": list, "dict": dict,
    "set": set, "tuple": tuple, "min": min, "max": max,
    "sum": sum, "sorted": sorted, "enumerate": enumerate,
    "zip": zip, "abs": abs, "round": round, "isinstance": isinstance,
    "type": type, "bool": bool, "any": any, "all": all,
    "reversed": reversed, "map": map, "filter": filter,
    "True": True, "False": False, "None": None,
    "ValueError": ValueError, "TypeError": TypeError,
    "IndexError": IndexError, "KeyError": KeyError,
    "Exception": Exception, "RuntimeError": RuntimeError,
}

# Patterns that indicate dangerous operations
BLOCKED_PATTERNS = re.compile(
    r'\bimport\b|__import__|open\s*\(|exec\s*\(|eval\s*\(|'
    r'getattr\s*\(|globals\s*\(|locals\s*\(|'
    r'subprocess|os\.|sys\.|shutil|socket|ctypes|'
    r'__builtins__|__subclasses__|__class__|'
    r'compile\s*\(|__code__|__globals__',
    re.IGNORECASE,
)

# Defaults (overridden by config if available)
_DEFAULT_TIMEOUT = 10
_DEFAULT_MAX_OUTPUT = 10240


def _get_config_value(key: str, default: Any) -> Any:
    """Safely read a config value, returning default if config is unavailable."""
    try:
        from core.config import CONFIG
        return getattr(CONFIG, key, default)
    except Exception:
        return default


def _check_blocked(code: str) -> str:
    """Return an error message if code contains blocked patterns, else empty string."""
    match = BLOCKED_PATTERNS.search(code)
    if match:
        return f"blocked_operation: {match.group()}"
    return ""


def _exec_sandboxed(code: str, variables: dict[str, Any], timeout: float, max_output: int) -> Dict[str, Any]:
    """Execute code in a sandboxed environment with timeout and output limits."""
    block_reason = _check_blocked(code)
    if block_reason:
        return {"stdout": "", "result": "", "error": block_reason}

    buffer = io.StringIO()
    local_scope = dict(variables)

    def _run():
        with contextlib.redirect_stdout(buffer):
            exec(code, {"__builtins__": SAFE_BUILTINS}, local_scope)

    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(_run)
        future.result(timeout=timeout)
    except FutureTimeout:
        return {"stdout": "", "result": "", "error": f"execution_timeout ({timeout}s)"}
    except Exception:
        stdout = buffer.getvalue()
        if len(stdout) > max_output:
            stdout = stdout[:max_output] + "...[truncated]"
        return {"stdout": stdout, "result": "", "error": traceback.format_exc(limit=1).strip()}
    finally:
        executor.shutdown(wait=False)

    stdout = buffer.getvalue()
    if len(stdout) > max_output:
        stdout = stdout[:max_output] + "...[truncated]"
    return {
        "stdout": stdout,
        "result": str(local_scope.get("result", "")).strip(),
        "error": "",
    }


class CodeInterpreterTool:
    """Sandboxed code interpreter with restricted builtins and timeout."""

    def __init__(self) -> None:
        # 说明：旧实现构造函数里会 eager 导入 langchain_experimental 的 PythonAstREPLTool，
        # 但 run() 实际始终走 _exec_sandboxed（PythonAstREPLTool 不做危险操作拦截）。
        # 该导入会级联加载 pandas/pyarrow/datasets/torch 等重型依赖（耗时数秒，且在某些
        # 环境下与 sentence-transformers 的原生扩展冲突），因此这里不再加载。
        self._tool = None

    def run(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        code = str(payload.get("code") or "").strip()
        variables = payload.get("variables") if isinstance(payload.get("variables"), dict) else {}
        if not code:
            return {"stdout": "", "result": "", "error": "missing_code"}

        timeout = _get_config_value("code_interpreter_timeout_seconds", _DEFAULT_TIMEOUT)
        max_output = _get_config_value("code_interpreter_max_output_bytes", _DEFAULT_MAX_OUTPUT)

        # Always use sandboxed exec (even if PythonAstREPLTool is available)
        # because PythonAstREPLTool does not block dangerous operations
        return _exec_sandboxed(code, variables, timeout=timeout, max_output=max_output)
