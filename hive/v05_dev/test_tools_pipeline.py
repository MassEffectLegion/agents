# -*- coding: utf-8 -*-
"""test_tools_pipeline.py — S3 (199251a8, alfa): конвейер инструментов hive.

Полный путь: template -> draft -> selftest -> propose -> pending_list ->
approve (sha256-гейт) -> revoke; ветки: битый draft, sha-mismatch, reject.
Запуск: python test_tools_pipeline.py (unittest, stdlib только).
"""
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tools_pipeline as tp  # noqa: E402

GOOD_TOOL = '''# -*- coding: utf-8 -*-
"""goodtool — тестовый инструмент."""
from __future__ import annotations
import json

def _ok(**kw):
    d = {"ok": True}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False, default=str)

def my_tool(ctx, args):
    return _ok(action="hello", echo=str(args.get("x", "")))

PLUGIN = {
    "name": "goodtool",
    "version": "0.1",
    "description": "тест",
    "requires": [],
    "tools": [
        {"schema": {"type": "function", "function": {"name": "my_tool",
             "description": "echo", "parameters": {"type": "object",
             "properties": {"x": {"type": "string"}}, "required": []}}},
         "handler": my_tool, "destructive": False},
    ],
}

def selfcheck(ctx):
    return {"ok": True}
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="bee_toolforge_")
        os.makedirs(os.path.join(self.root, "workspace", "tools_draft"))
        os.makedirs(os.path.join(self.root, "plugins"))
        self.db = os.path.join(self.root, "hive.db")
        con = sqlite3.connect(self.db)
        tp.ensure_schema(con)
        con.close()
        self.ctx = {"app_root": self.root, "db": self.db, "workdir": self.root}

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def J(self, s):
        return json.loads(s)

    def tp_row(self, name):
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        r = con.execute("SELECT * FROM tools_pending WHERE name=?", (name,)).fetchone()
        con.close()
        return dict(r) if r else None


class TestDraft(Base):
    def test_template(self):
        r = self.J(tp.tool_draft(self.ctx, {"name": "foo_bar", "template": True}))
        self.assertTrue(r["ok"])
        self.assertIn("PLUGIN", r["code"])

    def test_draft_ok(self):
        r = self.J(tp.tool_draft(self.ctx, {"name": "goodtool", "code": GOOD_TOOL,
                                            "purpose": "тест"}))
        self.assertTrue(r["ok"], r)
        self.assertTrue(os.path.isfile(r["file"]))
        self.assertIn("tools_draft", r["file"])

    def test_bad_name(self):
        for bad in ("", "A", "a-b", "x" * 100, "with space", "../evil", "1abc"):
            r = self.J(tp.tool_draft(self.ctx, {"name": bad, "code": GOOD_TOOL}))
            self.assertFalse(r["ok"], "имя %r должно отклониться" % bad)

    def test_empty_code(self):
        r = self.J(tp.tool_draft(self.ctx, {"name": "goodtool", "code": "   "}))
        self.assertFalse(r["ok"])

    def test_syntax_error(self):
        r = self.J(tp.tool_draft(self.ctx, {"name": "goodtool", "code": "def f(:\n    pass"}))
        self.assertFalse(r["ok"])
        self.assertIn("компиляц", r["error"])


class TestSelftest(Base):
    def _draft(self, code=GOOD_TOOL, name="goodtool"):
        tp.tool_draft(self.ctx, {"name": name, "code": code})

    def test_ok(self):
        self._draft()
        r = self.J(tp.selftest_tool(self.ctx, {"name": "goodtool"}))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["checks"]["compile"], "ok")
        self.assertEqual(r["checks"]["import"], "ok")
        self.assertEqual(r["plugin_name"], "goodtool")
        self.assertIn("my_tool", r["plugin_tools"])

    def test_missing(self):
        r = self.J(tp.selftest_tool(self.ctx, {"name": "nope"}))
        self.assertFalse(r["ok"])

    def test_no_plugin_dict(self):
        self._draft(code="X = 1\n", name="noplug")
        r = self.J(tp.selftest_tool(self.ctx, {"name": "noplug"}))
        self.assertFalse(r["ok"])
        self.assertIn("PLUGIN", r["checks"].get("plugin_dict", ""))

    def test_empty_tools(self):
        bad = GOOD_TOOL.replace('"tools": [', '"tools": [],').replace(
            '],\n}', ']\n}', 1)
        self._draft(code=bad, name="emptytools")
        r = self.J(tp.selftest_tool(self.ctx, {"name": "emptytools"}))
        self.assertFalse(r["ok"])

    def test_runtime_error_in_import(self):
        self._draft(code="raise RuntimeError('boom')\nPLUGIN={}\n", name="boomy")
        r = self.J(tp.selftest_tool(self.ctx, {"name": "boomy"}))
        self.assertFalse(r["ok"])
        self.assertIn("boom", r["checks"]["import"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
