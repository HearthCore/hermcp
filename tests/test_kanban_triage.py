"""Registry/CLI contract checks; no gateway, model or live board needed."""
import json
import subprocess
import unittest
from unittest.mock import Mock, patch

from hermcp.registry import Principal, install_meta_tools
from hermcp.scopes import Scopes
from hermcp.settings import Settings
from hermcp.tools import load_all
from hermcp.tools import kanban


class TestKanbanTriage(unittest.TestCase):
    def setUp(self):
        self.reg = load_all()
        if "hermes_call" not in self.reg.tools:
            install_meta_tools(self.reg)
        self.audit = Mock()

    def invoke(self, verb, args, **scope):
        principal = Principal("test", "operator", Scopes(**({"access": "write", **scope})))
        return self.reg.invoke("kanban_" + verb, args, principal, Settings(), self.audit)

    def test_preview_and_scope(self):
        for verb in ("specify", "decompose"):
            with self.subTest(verb=verb), patch.object(kanban, "run_hermes") as run:
                args = {"task_id": "t_1234", "board": "sandbox", "dry_run": True}
                reply = self.invoke(verb, args)
                self.assertTrue(reply["ok"], reply)
                self.assertFalse(reply["result"]["applied"])
                self.assertEqual(reply["result"]["would_run"],
                                 ["hermes", "kanban", "--board", "sandbox", verb,
                                  "t_1234", "--author", "hermcp:operator", "--json"])
                for scope in ({"access": "read"}, {"profiles": ["worker"]}, {"toolsets": ["chat"]},
                              {"deny_tools": ["kanban_" + verb]}):
                    self.assertEqual(self.invoke(verb, args, **scope)["error"]["code"], "forbidden")
                run.assert_not_called()

    def test_native_success_and_board(self):
        for verb in ("specify", "decompose"):
            with self.subTest(verb=verb):
                outcome = {"task_id": "t_1234", "ok": True, "reason": "promoted"}
                if verb == "decompose":
                    outcome.update(fanout=True, child_ids=["t_5678"])
                cp = subprocess.CompletedProcess([], 0, json.dumps(outcome), "")
                with patch.object(kanban, "run_hermes", return_value=cp) as run, \
                     patch.object(kanban, "cli_json", return_value={"task": {"status": "ready"}}) as show:
                    result = self.invoke(verb, {"task_id": "t_1234", "board": "sandbox"})
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(result["result"]["result"], outcome)
                    self.assertEqual(result["result"]["status"], "ready")
                    run.assert_called_once_with(["kanban", "--board", "sandbox", verb, "t_1234",
                                                 "--author", "hermcp:operator", "--json"], None, 300)
                    show.assert_called_once_with(["kanban", "--board", "sandbox", "show", "t_1234", "--json"],
                                                 None, 30)
                    self.assertEqual(self.audit.write.call_args.kwargs["status"], "ok")

    def test_native_failures_are_not_success(self):
        for code, reason in ((1, "unknown task id"), (1, "task is not in triage"),
                             (1, "LLM error: TimeoutError"), (0, "native refusal")):
            outcome = {"task_id": "t_1234", "ok": False, "reason": reason}
            cp = subprocess.CompletedProcess([], code, json.dumps(outcome), "")
            with patch.object(kanban, "run_hermes", return_value=cp), patch.object(kanban, "cli_json") as show:
                result = self.invoke("decompose", {"task_id": "t_1234"})
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"]["message"], reason)
                show.assert_not_called()
                self.assertEqual(self.audit.write.call_args.kwargs["status"], "cli_error")
