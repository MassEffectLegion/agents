# -*- coding: utf-8 -*-
"""test_tools_pipeline_b.py — S3 часть B: propose/approve/reject/revoke + sha256-гейт."""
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
from test_tools_pipeline import GOOD_TOOL, Base  # noqa: E402


class TestProposeGate(Base):
    def _full(self):
        tp.tool_draft(self.ctx, {"name": "goodtool", "code": GOOD_TOOL, "purpose": "тест"})
        return tp.selftest_tool(self.ctx, {"name": "goodtool"})

    def test_propose_requires_draft(self):
        r = self.J(tp.propose_tool(self.ctx, {"name": "ghost"}))
        self.assertFalse(r["ok"])

    def test_propose_requires_selftest(self):
        tp.tool_draft(self.ctx, {"name": "badtool", "code": "raise 1\n"})
        r = self.J(tp.propose_tool(self.ctx, {"name": "badtool"}))
        self.assertFalse(r["ok"])
        self.assertIn("selftest", r["error"])

    def test_propose_pending(self):
        self._full()
        r = self.J(tp.propose_tool(self.ctx, {"name": "goodtool"}))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["status"], "pending")
        row = self.tp_row("goodtool")
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "pending")
        # файл НЕ скопирован в plugins/ — НЕ активирован
        self.assertEqual(os.listdir(os.path.join(self.root, "plugins")), [])

    def test_propose_idempotent_update(self):
        self._full()
        r1 = self.J(tp.propose_tool(self.ctx, {"name": "goodtool"}))
        r2 = self.J(tp.propose_tool(self.ctx, {"name": "goodtool"}))
        self.assertTrue(r1["ok"] and r2["ok"])
        self.assertEqual(r1["id"], r2["id"])
        self.assertEqual(r2["action"], "updated")

    def test_pending_list(self):
        self._full()
        tp.propose_tool(self.ctx, {"name": "goodtool"})
        r = self.J(tp.pending_list(self.ctx, {}))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["items"][0]["name"], "goodtool")
        self.assertIn("sha16", r["items"][0])
        self.assertNotIn("sha256", r["items"][0])
        r2 = self.J(tp.pending_list(self.ctx, {"status": "pending"}))
        self.assertEqual(r2["count"], 1)
        r3 = self.J(tp.pending_list(self.ctx, {"status": "revoked"}))
        self.assertEqual(r3["count"], 0)

    def test_approve_full_gate(self):
        self._full()
        tp.propose_tool(self.ctx, {"name": "goodtool"})
        r = self.J(tp.approve_tool(self.ctx, {"name": "goodtool", "decided_by": "alfa_ui"}))
        self.assertTrue(r["ok"], r)
        self.assertTrue(os.path.isfile(r["active_file"]))
        self.assertTrue(r["active_file"].endswith(os.path.join("plugins", "hive_plugin_goodtool.py")))
        row = self.tp_row("goodtool")
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["decided_by"], "alfa_ui")
        self.assertTrue(row["file"].endswith(os.path.join("plugins", "hive_plugin_goodtool.py")))

    def test_approve_sha_mismatch(self):
        self._full()
        tp.propose_tool(self.ctx, {"name": "goodtool"})
        # подмена файла после propose (как бы «агент поправил код сам»)
        f = os.path.join(self.root, "workspace", "tools_draft", "goodtool.py")
        with io.open(f, "a", encoding="utf-8") as fh:
            fh.write("\n# tampered\n")
        r = self.J(tp.approve_tool(self.ctx, {"name": "goodtool"}))
        self.assertFalse(r["ok"], r)
        self.assertIn("sha256", r["error"])
        row = self.tp_row("goodtool")
        self.assertEqual(row["status"], "rejected")
        # после mismatch инструмент нельзя одобрить без нового propose
        r2 = self.J(tp.approve_tool(self.ctx, {"name": "goodtool"}))
        self.assertFalse(r2["ok"])

    def test_reject(self):
        self._full()
        tp.propose_tool(self.ctx, {"name": "goodtool"})
        r = self.J(tp.reject_tool(self.ctx, {"name": "goodtool", "note": "не нужно"}))
        self.assertTrue(r["ok"], r)
        row = self.tp_row("goodtool")
        self.assertEqual(row["status"], "rejected")
        self.assertIn("не нужно", row["note"])
        # reject повторный — ошибка (не pending)
        r2 = self.J(tp.reject_tool(self.ctx, {"name": "goodtool"}))
        self.assertFalse(r2["ok"])

    def test_reject_then_repropose(self):
        self._full()
        tp.propose_tool(self.ctx, {"name": "goodtool"})
        self.J(tp.reject_tool(self.ctx, {"name": "goodtool", "note": "пересмотри"}))
        # агент исправил и перепредложил -> снова pending
        r = self.J(tp.propose_tool(self.ctx, {"name": "goodtool"}))
        self.assertTrue(r["ok"], r)
        row = self.tp_row("goodtool")
        self.assertEqual(row["status"], "pending")

    def test_revoke(self):
        self._full()
        tp.propose_tool(self.ctx, {"name": "goodtool"})
        tp.approve_tool(self.ctx, {"name": "goodtool"})
        r = self.J(tp.revoke_tool(self.ctx, {"name": "goodtool"}))
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["file_removed"])
        row = self.tp_row("goodtool")
        self.assertEqual(row["status"], "revoked")
        # revoked нельзя одобрить повторно (нужен новый draft)
        r2 = self.J(tp.approve_tool(self.ctx, {"name": "goodtool"}))
        self.assertFalse(r2["ok"])

    def test_revoke_not_approved(self):
        self._full()
        tp.propose_tool(self.ctx, {"name": "goodtool"})
        r = self.J(tp.revoke_tool(self.ctx, {"name": "goodtool"}))
        self.assertFalse(r["ok"])

    def test_plugin_not_exposing_gate(self):
        names = [t["schema"]["function"]["name"] for t in tp.PLUGIN["tools"]]
        self.assertEqual(sorted(names),
                         ["tool_draft", "tool_pending_list", "tool_propose", "tool_selftest"])
        self.assertNotIn("approve_tool", names)
        self.assertNotIn("reject_tool", names)
        self.assertNotIn("revoke_tool", names)
        # selfcheck плагина
        sc = tp.selfcheck(self.ctx)
        self.assertTrue(sc["ok"], sc)
        self.assertTrue(sc["db_exists"])

    def test_end_to_end_second_tool(self):
        # второй инструмент с другим именем — полный путь
        code2 = GOOD_TOOL.replace("goodtool", "secondtool")
        tp.tool_draft(self.ctx, {"name": "secondtool", "code": code2})
        st = self.J(tp.selftest_tool(self.ctx, {"name": "secondtool"}))
        self.assertTrue(st["ok"], st)
        pr = self.J(tp.propose_tool(self.ctx, {"name": "secondtool"}))
        self.assertTrue(pr["ok"], pr)
        ap = self.J(tp.approve_tool(self.ctx, {"name": "secondtool"}))
        self.assertTrue(ap["ok"], ap)
        lst = self.J(tp.pending_list(self.ctx, {}))
        self.assertEqual(lst["count"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
