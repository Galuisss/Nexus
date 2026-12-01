"""Catalog coverage for UI bindings and structured service errors."""

import ast
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "src/nexus"
STATIC = ROOT / "static"
STRING = r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""


class CopyTests(unittest.TestCase):
    def test_catalog_coverage_and_parameters(self):
        catalog = {}
        for line in (STATIC / "en.js").read_text().splitlines():
            match = re.match(r'  ("(?:\\.|[^"\\])*"): (.*?)(?:,)?$', line)
            if not match:
                continue
            key = json.loads(match[1])
            self.assertNotIn(key, catalog, f"Duplicate catalog entry: {key}")
            catalog[key] = match[2]
            if match[2].startswith('"'):
                translated = json.loads(match[2])
                self.assertEqual(
                    set(re.findall(r"\{\d+\}", key)), set(re.findall(r"\{\d+\}", translated)), key
                )
        self.assertGreater(len(catalog), 700)
        required = set()
        for path in [*STATIC.glob("*.js"), *STATIC.glob("*.html")]:
            if path.name == "en.js":
                continue
            source = path.read_text()
            required.update(
                ast.literal_eval(match[1]) for match in re.finditer(r"\bt\(\s*" + STRING, source)
            )
            required.update(re.findall(r'data-i18n(?:-[a-z-]+)?="([^"$]+)"', source))
            required.update(
                ast.literal_eval(match[1])
                for match in re.finditer(r"(?:new ApiError|toast)\(\s*" + STRING, source)
            )
            if path.name in {"feedback.js", "api.js", "pwa.js"}:
                required.update(
                    match[1] for match in re.finditer(r"'([^'\n]*[\u4e00-\u9fff][^'\n]*)'", source)
                )
            required.update(
                ast.literal_eval(match[1])
                for match in re.finditer(r"this\.status\(" + STRING, source)
            )
        for path in ROOT.glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "NexusError"
                    and node.args
                ):
                    self.assertNotIsInstance(
                        node.args[0],
                        ast.JoinedStr,
                        f"{path.name}:{node.lineno}: Use a message template and values",
                    )
                    for value in ast.walk(node.args[0]):
                        if isinstance(value, ast.Constant) and isinstance(value.value, str):
                            if re.search(r"[\u4e00-\u9fff]", value.value):
                                required.add(value.value)
        self.assertEqual(
            sorted(key for key in required if "${" not in key and key not in catalog), []
        )

    def test_structured_error_keeps_human_and_translatable_forms(self):
        from nexus.errors import NexusError

        error = NexusError("名称已存在：{0}", code="exists", values=("demo",), status_code=409)
        self.assertEqual(str(error), "名称已存在：demo")
        self.assertEqual(
            error.detail(),
            {
                "message": "名称已存在：demo",
                "code": "exists",
                "messageTemplate": "名称已存在：{0}",
                "messageValues": ("demo",),
            },
        )

    def test_retry_snapshot_keeps_native_cause(self):
        from nexus.session_state import SessionState

        state = SessionState()
        failure = {
            "message": "Selected model is at capacity.",
            "codexErrorInfo": "serverOverloaded",
        }
        params = {"threadId": "thread", "turnId": "turn", "willRetry": True, "error": failure}
        state.apply("local", "error", params)
        state.apply("local", "item/commandExecution/outputDelta", {**params, "delta": "output"})
        self.assertEqual(state.retrying_turns[("local", "thread")], {"turnId": "turn", **failure})
        state.apply("local", "turn/completed", {**params, "turn": {"id": "turn", "items": []}})
        self.assertNotIn(("local", "thread"), state.retrying_turns)
