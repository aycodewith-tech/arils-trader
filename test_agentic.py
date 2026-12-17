#!/usr/bin/env python3
"""Scripted-LLM integration test for the Android ARIA build (no network, no cost).

Runs with HOME=/tmp/aria_itest_home so nothing in the user's real ~/.aria is touched.
Proves the supervisor gate, evidence rule, text push-back, token meter and super strict.
"""
import os, sys, json, shutil

APP_DIR = "/Users/aacellular/Downloads/arils-main"
sys.path.insert(0, APP_DIR)

# sandbox HOME (set by caller too, but make sure)
os.environ["HOME"] = "/tmp/aria_itest_home"
os.makedirs("/tmp/aria_itest_home", exist_ok=True)

import brain
import tools
from brain import AgentManager, EventBus, ConfirmationBroker

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


class FakeDevice:
    mode = "none"
    info = {"model": "FakeAndroid", "android": "11"}
    def shell(self, *a, **k):
        return False, "no device in test"
    def screen_size(self):
        return 1080, 2400


class CaptureBus:
    def __init__(self):
        self.events = []
    def publish(self, ev):
        self.events.append(ev)


def make_manager(super_strict=False, max_rounds=40):
    bus = CaptureBus()
    confirm = ConfirmationBroker(bus)
    confirm.auto_yes = True
    plugins = tools.PluginManager()
    learnings = tools.LearningStore()
    attachments = tools.AttachmentStore()
    mcp = tools.MCPManager()
    am = AgentManager(FakeDevice(), bus, confirm, plugins, learnings, attachments, mcp)
    am.settings["keys"] = {"openai": "sk-test-key"}
    am.settings["supervisor"] = True
    am.settings["plan_mode"] = True
    am.settings["super_strict"] = super_strict
    am.settings["max_rounds"] = max_rounds
    am.settings["brain_improvements"] = False
    am.sessions.current()          # create a session in the sandbox home
    return am, bus


AGENT = {"provider": "openai", "model": "gpt-4o-mini",
         "system_prompt": tools.SYSTEM_PROMPT}

USAGE = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
         "estimated": False}


def tool_use(name, args, text="", usage=None):
    return {"type": "tool_use", "text": text,
            "calls": [{"id": f"c_{name}_{json.dumps(args)[:12]}", "name": name, "args": args}],
            "usage": usage or dict(USAGE)}


def text_resp(text, usage=None):
    return {"type": "text", "text": text, "usage": usage or dict(USAGE)}


def run_script(am, script, user_input, long_term=False):
    """Drive _run_agentic with a scripted LLM. Returns (out, ok, tool_results, errors)."""
    state = {"i": 0, "system": None}
    results = []
    errors = []

    orig_call = brain.call_llm
    orig_append = AgentManager._append_tool_result

    def fake_call_llm(provider, key, model, system, messages, tools_, thinking=None):
        state["system"] = system
        i = state["i"]
        state["i"] += 1
        if i >= len(script):
            return text_resp("(script exhausted after %d responses)" % len(script))
        r = script[i]
        return r(messages) if callable(r) else r

    def capture_append(messages, adapter, call, result):
        results.append((call["name"], str(result)))
        return orig_append(messages, adapter, call, result)

    brain.call_llm = fake_call_llm
    AgentManager._append_tool_result = staticmethod(capture_append)
    try:
        cancel = tools.CancelToken()
        out, ok = am._run_agentic("Android Auto-Pilot", AGENT, user_input, cancel, long_term)
    finally:
        brain.call_llm = orig_call
        AgentManager._append_tool_result = orig_append
    return out, ok, results, state


TMP = "/tmp/aria_itest_files"
shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(TMP, exist_ok=True)
NOTE = os.path.join(TMP, "note.txt")


# ===========================================================================
print("\nTEST 1 — full pipeline: mutate -> premature task_complete blocked -> plan ->")
print("         evidence-less done refused -> verify -> steps done -> complete allowed")
# ===========================================================================
am, bus = make_manager()
am.settings["max_rounds"] = 30
script1 = [
    tool_use("write_file", {"path": NOTE, "content": "hello aria"}),               # 0 mutate
    tool_use("task_complete", {"summary": "all done trust me"}),                     # 1 blocked
    tool_use("plan_task", {"goal": "write then verify note.txt",
                           "steps": ["write note.txt", "verify note.txt content"]}),  # 2
    tool_use("update_step", {"id": 1, "status": "done", "evidence": ""}),            # 3 refused
    tool_use("read_file", {"path": NOTE}),                                           # 4 verify
    tool_use("update_step", {"id": 1, "status": "done",
                             "evidence": "read_file returned: hello aria"}),          # 5
    tool_use("update_step", {"id": 2, "status": "done",
                             "evidence": "list_dir shows note.txt in " + TMP}),       # 6
    tool_use("task_complete", {"summary": "Wrote note.txt and verified it: 'hello aria'"}),  # 7
    text_resp("unreachable"),
]
out1, ok1, res1, st1 = run_script(am, script1, "write a file and then verify it")

check("T1 run succeeded", ok1 is True, f"ok={ok1}")
check("T1 final summary is the verified completion",
      "Wrote note.txt and verified it" in out1, out1[:90])
check("T1 premature task_complete was blocked",
      any("NOT verified" in r for n, r in res1 if n == "task_complete"),
      next((r[:80] for n, r in res1 if n == "task_complete"), ""))
check("T1 supervisor phase event emitted",
      any(e.get("kind") == "phase" and "Supervisor blocked task_complete" in str(e.get("payload"))
          for e in bus.events if e.get("type") == "agent_event"))
check("T1 done-without-evidence REFUSED",
      any(n == "update_step" and "REFUSED" in r for n, r in res1),
      next((r[:90] for n, r in res1 if n == "update_step"), ""))
check("T1 the refused step was later accepted WITH evidence",
      any(n == "update_step" and "step 1 -> done" in r for n, r in res1))
check("T1 plan report shows both steps done",
      any("2/2 steps done" in r for n, r in res1 if n == "update_step"))
check("T1 model consumed 8 round-trips (script not exhausted)",
      st1["i"] == 8, f"rounds={st1['i']}")
snap = am.tokens.snapshot()
check("T1 token meter counted every round-trip",
      snap["run"]["calls"] == 8 and snap["run"]["total_tokens"] == 960,
      f"calls={snap['run']['calls']} tokens={snap['run']['total_tokens']}")
expected_cost = 8 * (100 / 1e6 * 0.15 + 20 / 1e6 * 0.60)
check("T1 cost matches gpt-4o-mini list price",
      abs(snap["run"]["cost_usd"] - expected_cost) < 1e-9,
      f"{snap['run']['cost_usd']} vs {expected_cost}")
check("T1 tokens events streamed live (start + 8 adds)",
      sum(1 for e in bus.events if e.get("type") == "agent_event" and e.get("kind") == "tokens") == 9,
      str(sum(1 for e in bus.events if e.get("type") == "agent_event" and e.get("kind") == "tokens")))

# ===========================================================================
print("\nTEST 2 — plain-text 'All done!' is rejected and pushed back to work")
# ===========================================================================
am2, bus2 = make_manager()
am2.settings["max_rounds"] = 30
script2 = [
    tool_use("write_file", {"path": NOTE, "content": "hello aria 2"}),   # 0 mutate
    text_resp("All done! ✅"),                                            # 1 rejected
    tool_use("plan_task", {"goal": "write then verify",
                           "steps": ["write note", "read note back"]}),   # 2
    text_resp("Finished, everything works."),                             # 3 rejected (plan open)
    tool_use("read_file", {"path": NOTE}),                                # 4 verify
    tool_use("update_step", {"id": 1, "status": "done", "evidence": "wrote it"}),  # 5
    tool_use("update_step", {"id": 2, "status": "done",
                             "evidence": "read_file shows: hello aria 2"}),        # 6
    text_resp("Done — note.txt written and read back: 'hello aria 2'"),   # 7 allowed
    text_resp("unreachable"),
]
out2, ok2, res2, st2 = run_script(am2, script2, "write a file and then verify it")
pushbacks = [e["payload"] for e in bus2.events
             if e.get("type") == "agent_event" and e.get("kind") == "phase"
             and "Supervisor rejected premature finish" in str(e.get("payload"))]
check("T2 run succeeded after push-back", ok2 is True, f"ok={ok2}")
check("T2 both premature text finishes were rejected", len(pushbacks) == 2, str(pushbacks))
check("T2 final text was accepted only once plan+verification were done",
      "hello aria 2" in out2, out2[:90])
check("T2 the model was pushed back to work (still consumed 8 rounds)",
      st2["i"] == 8, f"rounds={st2['i']}")

# ===========================================================================
print("\nTEST 3 — a model that just keeps claiming success is reported INCOMPLETE")
# ===========================================================================
am3, bus3 = make_manager()
am3.settings["max_rounds"] = 30
script3 = [tool_use("task_complete", {"summary": "trust me, done"}) for _ in range(12)]
out3, ok3, res3, st3 = run_script(am3, script3, "write a file and then verify it")
blocks3 = [e["payload"] for e in bus3.events
           if e.get("type") == "agent_event" and e.get("kind") == "phase"
           and "Supervisor blocked task_complete" in str(e.get("payload"))]
check("T3 stuck model is NOT reported as success", ok3 is False, f"ok={ok3}")
check("T3 result is flagged INCOMPLETE", out3.startswith("⚠ INCOMPLETE — supervisor refused task_complete"),
      out3[:80])
check("T3 supervisor blocked 6 times before giving up", len(blocks3) == 6, str(blocks3))
check("T3 the missing-plan rejection names plan_task",
      any("Call plan_task(goal, steps)" in r for n, r in res3 if n == "task_complete"))

# ===========================================================================
print("\nTEST 4 — a step marked failed with a reason does not block completion")
# ===========================================================================
am4, bus4 = make_manager()
am4.settings["max_rounds"] = 30
script4 = [
    tool_use("plan_task", {"goal": "two things", "steps": ["do a", "do b"]}),
    tool_use("update_step", {"id": 1, "status": "done", "evidence": "did a, verified"}),
    tool_use("update_step", {"id": 2, "status": "failed", "evidence": ""}),   # refused: no reason
    tool_use("update_step", {"id": 2, "status": "failed",
                             "evidence": "impossible: permission denied, tried 2 approaches"}),
    tool_use("task_complete", {"summary": "a done, b impossible (permission denied)"}),
    text_resp("unreachable"),
]
out4, ok4, res4, st4 = run_script(am4, script4, "do a and b and then verify both")
check("T4 failed-without-a-reason was refused",
      any(n == "update_step" and "REFUSED" in r for n, r in res4),
      next((r[:70] for n, r in res4 if n == "update_step" and "REFUSED" in r), ""))
check("T4 honest failure allowed completion", ok4 is True, f"ok={ok4} " + out4[:80])
check("T4 reported the failure rather than hiding it",
      "impossible" in out4 or "permission denied" in out4, out4[:90])

# ===========================================================================
print("\nTEST 5 — SUPER STRICT: no chatter, high effort, bigger round budget")
# ===========================================================================
am5, bus5 = make_manager(super_strict=True, max_rounds=40)
script5 = [
    tool_use("plan_task", {"goal": "g", "steps": ["a", "b"]},
             text="Sure! I will help you with that."),          # chatter must be suppressed
    tool_use("update_step", {"id": 1, "status": "done", "evidence": "a verified"},
             text="Now let me do the next one..."),
    tool_use("update_step", {"id": 2, "status": "done", "evidence": "b verified"},
             text="Almost there!"),
    tool_use("task_complete", {"summary": "a and b done and verified"}, text=""),
    text_resp("unreachable"),
]
out5, ok5, res5, st5 = run_script(am5, script5, "hi")
streams5 = [e for e in bus5.events if e.get("type") == "agent_event" and e.get("kind") == "stream"]
check("T5 run succeeded", ok5 is True, f"ok={ok5}")
check("T5 zero chatter streamed to the UI in strict mode", len(streams5) == 0, f"streams={len(streams5)}")
check("T5 super strict forces thinking effort high",
      am5._compute_thinking_effort("hi") == "high", am5._compute_thinking_effort("hi"))
check("T5 round budget raised from 40 to 60",
      "1/60" in str([e["payload"] for e in bus5.events if e.get("kind") == "phase"]),
      str([e["payload"] for e in bus5.events if e.get("kind") == "phase"][:1]))
check("T5 SUPER STRICT prompt injected",
      "SUPER STRICT MODE" in (st5["system"] or "").upper())
check("T5 PLAN prompt injected (planning mandatory in strict mode)",
      "Task protocol — MANDATORY" in (st5["system"] or ""))
check("T5 normal mode does NOT inject strict prompt", 
      "SUPER STRICT MODE" not in (st1["system"] or "").upper())

# ===========================================================================
print("\nTEST 6 — chat input does not demand a plan; a real task does")
# ===========================================================================
am6, bus6 = make_manager()
script6 = [text_resp("Hello! How can I help?"), text_resp("unreachable")]
out6, ok6, res6, st6 = run_script(am6, script6, "hi")
check("T6 'hi' answered without forcing a plan", ok6 is True and "Hello" in out6, out6[:60])
check("T6 plan prompt NOT injected for chat",
      "Task protocol — MANDATORY" not in (st6["system"] or ""))

# ===========================================================================
print("\n" + "=" * 70)
print(f"RESULT: {len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED: " + ", ".join(FAIL))
    sys.exit(1)
print("ALL INTEGRATION CHECKS PASSED")
