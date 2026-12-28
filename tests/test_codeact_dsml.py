"""Offline unit tests for leaked DSML tool-call markup handling (CodeAct).

Run with:  python -m unittest discover -s tests -v
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from window import agent as wa  # noqa: E402
try:
    from webui import local_agent as la  # noqa: E402
except Exception:  # pragma: no cover - optional heavy deps
    la = None

BAR = "\uff5c"  # full-width vertical bar ｜


def _double_bar_dsml(invoke: str) -> str:
    """DeepSeek official API style: double full-width bars."""
    b = BAR * 2
    return f"<{b}DSML{b} calls>\n{invoke}\n</{b}DSML{b} calls>"


def _single_bar_dsml(invoke: str) -> str:
    b = BAR
    return f"<{b}DSML{b} calls>\n{invoke}\n</{b}DSML{b} calls>"


PYTHON_INVOKE_DBL = (
    f'<{BAR}{BAR}DSML{BAR}{BAR} invoke name="python">\n'
    f'<{BAR}{BAR}DSML{BAR}{BAR} parameter name="code" string="true">'
    "import datetime\n"
    "print(datetime.date(2026, 12, 21).strftime('%A'))\n"
    f"</{BAR}{BAR}DSML{BAR}{BAR} parameter>\n"
    f"</{BAR}{BAR}DSML{BAR}{BAR} invoke>"
)

WRITE_FILE_INVOKE_DBL = (
    f'<{BAR}{BAR}DSML{BAR}{BAR} invoke name="write_file">\n'
    f'<{BAR}{BAR}DSML{BAR}{BAR} parameter name="path" string="true">notes.txt</{BAR}{BAR}DSML{BAR}{BAR} parameter>\n'
    f'<{BAR}{BAR}DSML{BAR}{BAR} parameter name="content" string="true">hello</{BAR}{BAR}DSML{BAR}{BAR} parameter>\n'
    f"</{BAR}{BAR}DSML{BAR}{BAR} invoke>"
)

WRITE_FILE_INVOKE_SGL = (
    f'<{BAR}DSML{BAR} invoke name="write_file">\n'
    f'<{BAR}DSML{BAR} parameter name="path" string="true">notes.txt</{BAR}DSML{BAR} parameter>\n'
    f'<{BAR}DSML{BAR} parameter name="content" string="true">hello</{BAR}DSML{BAR} parameter>\n'
    f"</{BAR}DSML{BAR} invoke>"
)


class _DSMLMixin:
    mod = None

    def test_detects_markup(self):
        self.assertTrue(self.mod.looks_like_tool_markup(_double_bar_dsml(PYTHON_INVOKE_DBL)))
        self.assertTrue(self.mod.looks_like_tool_markup(_single_bar_dsml(WRITE_FILE_INVOKE_SGL)))

    def test_python_wrapper_double_bar_becomes_code(self):
        text = _double_bar_dsml(PYTHON_INVOKE_DBL)
        calls = self.mod.parse_dsml_tool_calls(text)
        self.assertEqual([c["name"] for c in calls], ["python"])
        code = self.mod.dsml_calls_to_code(calls)
        self.assertIn("import datetime", code)
        self.assertIn("strftime('%A')", code)
        # must be raw python, not python(code='...')
        self.assertNotIn("python(", code)
        compile(code, "<dsml>", "exec")  # no syntax errors

    def test_double_bar_tool_call_becomes_python_call(self):
        text = _double_bar_dsml(WRITE_FILE_INVOKE_DBL)
        calls = self.mod.parse_dsml_tool_calls(text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["name"], "write_file")
        self.assertEqual(calls[0]["arguments"], {"path": "notes.txt", "content": "hello"})
        code = self.mod.dsml_calls_to_code(calls)
        self.assertEqual(code, "write_file(path='notes.txt', content='hello')")

    def test_single_bar_variant_still_supported(self):
        text = _single_bar_dsml(WRITE_FILE_INVOKE_SGL)
        calls = self.mod.parse_dsml_tool_calls(text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            self.mod.dsml_calls_to_code(calls),
            "write_file(path='notes.txt', content='hello')",
        )


class WindowAgentDsmlTests(_DSMLMixin, unittest.TestCase):
    mod = wa


@unittest.skipIf(la is None, "webui.local_agent unavailable")
class LocalAgentDsmlTests(_DSMLMixin, unittest.TestCase):
    mod = la


if __name__ == "__main__":
    unittest.main()
