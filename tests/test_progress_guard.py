"""Progress guard: a requirement in tasks/current*.md may be ticked only after a `message` to the user, and
`Status: DONE` only after the final report was sent. Run:  python3 -m unittest -v tests.test_progress_guard"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
P = None   # llm_proxy is imported in setUpClass: test_llm_proxy sets env vars BEFORE its import, so importing it at load time would break those tests

TASK = """# Task: Test formats
Status: IN_PROGRESS

## Requirements
- [x] R1: files created with evidence 19 files listed
- [ ] R2: send all formats
- [ ] R3: report
"""
LONG = "x" * 200


def call(name, cid="c1", **args):
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def edit_tick(old="- [ ] R2: send all formats", new="- [x] R2: send all formats done with output", path="tasks/current.md"):
    return call("edit_file", cid="e1", path=path, old_text=old, new_text=new)


def msg(text="*Progress Update*\n• Completed: R1 files created\n• Next Step: R2", cid="m1"):
    return call("message", cid=cid, content=text)


def payload(history=None):
    base = [{"role": "system", "content": "sys"}, {"role": "user", "content": "do the job"}]
    return {"tools": [{"function": {"name": n}} for n in ("message", "edit_file", "write_file", "exec")],
            "messages": base + (history or [])}


def assistant(*calls):
    return {"role": "assistant", "content": None, "tool_calls": list(calls)}


def tool_result(cid, text="Message sent to user"):
    return {"role": "tool", "tool_call_id": cid, "content": text}


class ProgressGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global P
        import llm_proxy
        P = llm_proxy

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "tasks"))
        with open(os.path.join(self.tmp, "tasks", "current.md"), "w", encoding="utf-8") as fh:
            fh.write(TASK)
        self._ws, P.WORKSPACE = P.WORKSPACE, self.tmp

    def tearDown(self):
        P.WORKSPACE = self._ws

    def test_tick_without_message_is_blocked(self):
        v = P.progress_violation(payload(), [edit_tick()])
        self.assertEqual(v[0], "tick_without_progress")
        self.assertEqual(v[1], 0)

    def test_message_before_tick_in_same_response_is_ok(self):
        self.assertIsNone(P.progress_violation(payload(), [msg(), edit_tick()]))

    def test_message_after_tick_in_same_response_is_not_enough(self):
        self.assertEqual(P.progress_violation(payload(), [edit_tick(), msg()])[0], "tick_without_progress")

    def test_message_in_an_earlier_response_counts(self):
        h = [assistant(msg()), tool_result("m1")]
        self.assertIsNone(P.progress_violation(payload(h), [edit_tick()]))

    def test_tiny_or_failed_message_does_not_count(self):
        h = [assistant(msg("ok")), tool_result("m1")]
        self.assertEqual(P.progress_violation(payload(h), [edit_tick()])[0], "tick_without_progress")
        h = [assistant(msg()), tool_result("m1", "Error: telegram send failed")]
        self.assertEqual(P.progress_violation(payload(h), [edit_tick()])[0], "tick_without_progress")

    def test_one_message_covers_only_one_tick(self):
        prev_tick = edit_tick(old="- [ ] R1", new="- [x] R1 something done here")
        h = [assistant(msg(), prev_tick), tool_result("e1", "edited")]
        self.assertEqual(P.progress_violation(payload(h), [edit_tick()])[0], "tick_without_progress")
        two = [msg(), edit_tick(), edit_tick(old="- [ ] R3: report", new="- [x] R3: report sent ok")]
        self.assertEqual(P.progress_violation(payload(), two)[0], "tick_without_progress")
        self.assertEqual(P.progress_violation(payload(), two)[1], 2)

    def test_log_edit_without_tick_is_free(self):
        log = call("edit_file", path="tasks/current.md", old_text="## Log", new_text="## Log\n- 20:16 started")
        self.assertIsNone(P.progress_violation(payload(), [log]))

    def test_other_files_and_other_tools_are_free(self):
        other = call("edit_file", path="notes.md", old_text="- [ ] a", new_text="- [x] a")
        self.assertIsNone(P.progress_violation(payload(), [other, call("exec", command="ls")]))

    def test_write_file_only_counts_new_ticks(self):
        same = call("write_file", path="tasks/current.md", content=TASK.replace("IN_PROGRESS", "IN_PROGRESS "))
        self.assertIsNone(P.progress_violation(payload(), [same]))
        more = call("write_file", path="tasks/current.md", content=TASK.replace("- [ ] R2", "- [x] R2"))
        self.assertEqual(P.progress_violation(payload(), [more])[0], "tick_without_progress")

    def test_exec_sed_tick_is_blocked_but_reading_is_not(self):
        sed = call("exec", command="sed -i 's/\\[ \\] R2/[x] R2/' /root/.picoclaw/workspace/tasks/current.md")
        self.assertEqual(P.progress_violation(payload(), [sed])[0], "tick_without_progress")
        read = call("exec", command="cat tasks/current.md | grep -c '\\[ \\]'")
        self.assertIsNone(P.progress_violation(payload(), [read]))

    def test_done_needs_full_report_and_no_open_items(self):
        done = call("edit_file", path="tasks/current.md", old_text="Status: IN_PROGRESS", new_text="Status: DONE")
        self.assertEqual(P.progress_violation(payload(), [done])[0], "done_with_open_items")   # R2, R3 still [ ]
        with open(os.path.join(self.tmp, "tasks", "current.md"), "w", encoding="utf-8") as fh:
            fh.write(TASK.replace("[ ]", "[x]"))
        self.assertEqual(P.progress_violation(payload(), [done])[0], "done_without_report")
        self.assertEqual(P.progress_violation(payload(), [msg("short update here ok, not a full report")] + [done])[0],
                         "done_without_report")
        self.assertIsNone(P.progress_violation(payload(), [msg(LONG), done]))

    def test_last_tick_and_done_in_one_response(self):
        seq = [msg(), edit_tick(old="- [ ] R2: send all formats", new="- [x] R2: sent ok with output"),
               msg(LONG, cid="m2"),
               call("edit_file", path="tasks/current.md", old_text="- [ ] R3: report", new_text="- [x] R3: report sent ok"),
               call("edit_file", path="tasks/current.md", old_text="Status: IN_PROGRESS", new_text="Status: DONE")]
        v = P.progress_violation(payload(), seq)
        self.assertEqual(v[0], "done_without_report")          # R2 and R3 ticks each had a message; DONE needs the final report AFTER them
        self.assertEqual(v[1], 4)
        seq.insert(4, msg(LONG, cid="m3"))                     # final report between the last tick and DONE
        self.assertIsNone(P.progress_violation(payload(), seq))

    def test_background_jobs_and_missing_message_tool_are_exempt(self):
        p = payload()
        p["messages"][0]["content"] = "## Current Session\nChannel: telegram\nChat ID: 1\nSession: agent:cron-abc123"
        self.assertIsNone(P.progress_violation(p, [edit_tick()]))
        p = payload()
        p["tools"] = [{"function": {"name": "edit_file"}}]
        self.assertIsNone(P.progress_violation(p, [edit_tick()]))

    def test_switch_off(self):
        P.PROGRESS_GUARD = False
        try:
            self.assertIsNone(P.progress_violation(payload(), [edit_tick()]))
        finally:
            P.PROGRESS_GUARD = True

    def test_classify_returns_the_reason(self):
        comp = {"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [edit_tick()]}}]}
        self.assertEqual(P.classify(comp, payload()), "tick_without_progress")
        self.assertIn("tick_without_progress", P.NUDGES)
        comp = {"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [msg(), edit_tick()]}}]}
        self.assertIsNone(P.classify(comp, payload()))

    def test_fallback_inserts_the_message_before_the_tick(self):
        comp = {"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [edit_tick()]}}]}
        v = P.progress_violation(payload(), comp["choices"][0]["message"]["tool_calls"])
        P.apply_progress_fallback(comp, payload(), *v)
        calls = comp["choices"][0]["message"]["tool_calls"]
        self.assertEqual([c["function"]["name"] for c in calls], ["message", "edit_file"])
        text = json.loads(calls[0]["function"]["arguments"])["content"]
        self.assertIn("Progress Update", text)
        self.assertIn("R2: send all formats done with output", text)
        self.assertIn("R3: report", text)                      # next open step
        self.assertIsNone(P.progress_violation(payload(), calls))   # the repaired response passes the guard

    def test_fallback_for_done_sends_summary_and_for_open_items_replaces_the_call(self):
        done = call("edit_file", path="tasks/current.md", old_text="Status: IN_PROGRESS", new_text="Status: DONE")
        comp = {"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [done]}}]}
        v = P.progress_violation(payload(), [done])
        self.assertEqual(v[0], "done_with_open_items")
        P.apply_progress_fallback(comp, payload(), *v)
        calls = comp["choices"][0]["message"]["tool_calls"]
        self.assertEqual([c["function"]["name"] for c in calls], ["message"])      # premature DONE dropped
        with open(os.path.join(self.tmp, "tasks", "current.md"), "w", encoding="utf-8") as fh:
            fh.write(TASK.replace("[ ]", "[x]"))
        comp = {"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [done]}}]}
        v = P.progress_violation(payload(), [done])
        self.assertEqual(v[0], "done_without_report")
        P.apply_progress_fallback(comp, payload(), *v)
        calls = comp["choices"][0]["message"]["tool_calls"]
        self.assertEqual([c["function"]["name"] for c in calls], ["message", "edit_file"])
        self.assertIn("Task Complete", json.loads(calls[0]["function"]["arguments"])["content"])

    def test_new_task_file_with_rule_line_is_not_mistaken_for_a_tick_or_done(self):
        content = ("# Task: x\nStatus: IN_PROGRESS\nRule: send `message` to the user BEFORE ticking a step; send the full final "
                   "report with `message` BEFORE marking the task finished.\n\n## Requirements\n- [ ] R1: a\n- [ ] R2: b\n")
        w = call("write_file", path="tasks/current.md", content=content)
        os.remove(os.path.join(self.tmp, "tasks", "current.md"))
        self.assertIsNone(P.progress_violation(payload(), [w]))


if __name__ == "__main__":
    unittest.main()
