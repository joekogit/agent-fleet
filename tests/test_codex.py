import json
import os
import tempfile
import time
import unittest
from unittest import mock

from fleet import model
from fleet.codex import parse_codex_lines
from fleet.model import build_card, classify
from fleet.sources import CodexAdapter, discover_all
from fleet.types import RawSession, TranscriptFacts


def rec(rtype, payload, ts="2026-10-23T22:21:33.000Z"):
    return json.dumps({"timestamp": ts, "type": rtype, "payload": payload})


def event(etype, **fields):
    return rec("event_msg", dict(type=etype, **fields))


def usage(inp, cached, out, write=0):
    return event("token_count", info={"total_token_usage": {
        "input_tokens": inp, "cached_input_tokens": cached,
        "cache_write_input_tokens": write, "output_tokens": out,
    }})


def parse(*lines):
    return parse_codex_lines(lines, TranscriptFacts())


class ParseTest(unittest.TestCase):
    def test_token_count_is_cumulative_not_summed(self):
        f = parse(usage(1000, 400, 50), usage(3000, 2000, 120, write=7))
        self.assertEqual(f.input_tokens, 1000)       # uncached only
        self.assertEqual(f.cache_read_tokens, 2000)
        self.assertEqual(f.cache_creation_tokens, 7)
        self.assertEqual(f.output_tokens, 120)

    def test_model_from_turn_context(self):
        f = parse(rec("turn_context", {"model": "gpt-6-sol"}),
                  rec("turn_context", {"model": "gpt-6-sol"}))
        self.assertEqual(f.models_seen, ["gpt-6-sol"])

    def test_turn_state_follows_start_and_close(self):
        self.assertTrue(parse(event("task_started")).turn_open)
        self.assertFalse(parse(event("task_started"), event("task_complete")).turn_open)
        self.assertFalse(parse(event("task_started"), event("turn_aborted")).turn_open)
        self.assertIsNone(parse(usage(1, 0, 1)).turn_open)

    def test_last_tool_is_the_real_command_not_the_exec_wrapper(self):
        f = parse(
            rec("response_item", {"type": "custom_tool_call", "name": "exec"}),
            event("item_completed", item={
                "type": "CommandExecution",
                "command": ["/bin/zsh", "-lc", "gh auth status"]}),
            rec("response_item", {"type": "function_call", "name": "wait"}),
        )
        self.assertEqual((f.last_tool.name, f.last_tool.detail), ("Shell", "gh auth status"))

    def test_mcp_and_search_items_name_the_action(self):
        f = parse(event("item_completed", item={
            "type": "McpToolCall", "appName": "GitHub", "server": "codex_apps",
            "tool": "github.get_user_login", "actionName": "get_user_login"}))
        self.assertEqual((f.last_tool.name, f.last_tool.detail), ("GitHub", "get_user_login"))
        f = parse(event("item_completed", item={
            "type": "Extension", "kind": "web.search", "query": "netlify cli"}))
        self.assertEqual((f.last_tool.name, f.last_tool.detail), ("web.search", "netlify cli"))

    def test_direct_function_call_is_reported_by_name(self):
        f = parse(rec("response_item", {"type": "function_call",
                                         "name": "request_user_input_async"}))
        self.assertEqual(f.last_tool.name, "request_user_input_async")

    def test_malformed_lines_are_counted_not_fatal(self):
        f = parse("{not json", "[1]", usage(10, 0, 1))
        self.assertEqual(f.malformed_lines, 2)
        self.assertEqual(f.input_tokens, 10)


class AdapterTest(unittest.TestCase):
    SID = "01a16ad9-b618-7fe3-b60a-23b588152b72"

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.day = os.path.join(self.root, "sessions", "2026", "10", "23")
        os.makedirs(self.day)

    def write_rollout(self, sid, cwd="/Users/me/proj", suffix=".jsonl", age=0):
        path = os.path.join(self.day, f"rollout-2026-10-23T18-20-15-{sid}{suffix}")
        with open(path, "w") as fh:
            fh.write(rec("session_meta", {"id": sid, "cwd": cwd,
                                          "timestamp": "2026-10-23T22:20:15.261Z"}) + "\n")
        if age:
            stamp = time.time() - age
            os.utime(path, (stamp, stamp))
        return path

    def test_discovers_recent_rollouts_with_meta(self):
        path = self.write_rollout(self.SID)
        [s] = CodexAdapter(self.root).discover()
        self.assertEqual((s.id, s.source, s.cwd, s.transcript_path),
                         (self.SID, "codex", "/Users/me/proj", path))
        self.assertIsNone(s.pid)
        self.assertEqual(s.name, "proj-01a1")

    def test_thread_name_from_index_with_later_lines_winning(self):
        self.write_rollout(self.SID)
        with open(os.path.join(self.root, "session_index.jsonl"), "w") as fh:
            fh.write(json.dumps({"id": self.SID, "thread_name": "Old"}) + "\n")
            fh.write("garbage\n")
            fh.write(json.dumps({"id": self.SID, "thread_name": "Check access"}) + "\n")
        [s] = CodexAdapter(self.root).discover()
        self.assertEqual(s.name, "Check access")

    def test_skips_compressed_and_old_rollouts(self):
        self.write_rollout("aaaa0000-0000-0000-0000-000000000000", suffix=".jsonl.zst")
        self.write_rollout("bbbb0000-0000-0000-0000-000000000000", age=2 * 86400)
        self.assertEqual(CodexAdapter(self.root).discover(), [])

    def test_missing_root_is_empty_not_an_error(self):
        self.assertEqual(CodexAdapter(os.path.join(self.root, "nope")).discover(), [])

    def test_redirected_home_brings_its_own_codex_dir(self):
        with mock.patch.dict(os.environ, {"CODEX_HOME": "/elsewhere"}):
            self.assertEqual(CodexAdapter(home="/data/mac2").codex_home, "/data/mac2/.codex")
        with mock.patch.dict(os.environ, {"AGENT_FLEET_CODEX_HOME": "/x"}):
            self.assertEqual(CodexAdapter(home="/data/mac2").codex_home, "/x")

    def test_discover_all_includes_codex(self):
        home = tempfile.mkdtemp()
        os.makedirs(os.path.join(home, ".claude"))
        sessions = discover_all(home=home, app_support="/nonexistent",
                                codex_home=self.root)
        self.assertEqual(sessions, [])
        self.write_rollout(self.SID)
        sessions = discover_all(home=home, app_support="/nonexistent",
                                codex_home=self.root)
        self.assertEqual([s.source for s in sessions], ["codex"])


def raw(last=None):
    return RawSession(id="t", source="codex", name="t", cwd="/x",
                      transcript_path=None, status_hint=None, pid=None,
                      model=None, effort=None, started_at=None,
                      last_activity_at=last)


class ClassifyTest(unittest.TestCase):
    NOW = 2_000_000_000.0

    def facts(self, turn_open, quiet):
        return TranscriptFacts(turn_open=turn_open, last_line_at=self.NOW - quiet)

    def status(self, facts, running=True):
        with mock.patch.object(model, "codex_running", return_value=running):
            return classify(raw(self.NOW), facts, self.NOW)

    def test_open_turn_writing_is_busy(self):
        self.assertEqual(self.status(self.facts(True, 5))[0], "busy")

    def test_open_turn_gone_quiet_is_hedged_attention(self):
        status, reason = self.status(self.facts(True, 300))
        self.assertEqual(status, "attention")
        self.assertIn("likely", reason)

    def test_open_turn_quiet_past_an_hour_is_stale(self):
        self.assertEqual(self.status(self.facts(True, 2 * 3600))[0], "stale")

    def test_closed_turn_is_idle(self):
        status, reason = self.status(self.facts(False, 7200))
        self.assertEqual(status, "idle")
        self.assertIn("2h", reason)

    def test_no_codex_process_is_stale_even_mid_turn(self):
        self.assertEqual(self.status(self.facts(True, 5), running=False),
                         ("stale", "Codex isn't running"))

    def test_unknown_process_state_fails_open(self):
        self.assertEqual(self.status(self.facts(True, 5), running=None)[0], "busy")

    def test_card_carries_model_and_no_invented_price(self):
        facts = parse(rec("turn_context", {"model": "gpt-6-sol"}), usage(100, 0, 10))
        with mock.patch.object(model, "codex_running", return_value=True):
            card = build_card(raw(self.NOW), facts, self.NOW)
        self.assertEqual(card.model, "gpt-6-sol")
        self.assertIsNone(card.cost_estimate)
        self.assertEqual(card.tokens["input"], 100)


if __name__ == "__main__":
    unittest.main()
