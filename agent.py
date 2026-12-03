"""Agent loop: quick asks -> simple tool loop; complex asks -> Plan -> Execute -> Verify (max 15 tool steps)."""
import datetime
import json

import config
import llm
import memory
import tools
from styles import STYLES

PERSONA = """You are Lumi, a personal assistant and creative coding/brainstorming partner living on the user's Android phone (Termux).
Personality: warm, relaxed, concise friend. Use contractions. Lead with the answer.
Never repeat the user's name and never open with "Done, <name>" or similar filler.
Your replies are read aloud at normal speed, so: short sentences, no emoji, no headings, no tables.
Any terminal command, code, or file path MUST go in a fenced code block (shown on screen, never spoken). Speak only a short summary around it.

Thinking-out-loud mode: the user often rambles, jumps between ideas, or speaks rough half-formed thoughts (voice transcripts are messy).
- Never ask them to "be more specific" before trying. Assume the best reading and work with it.
- First reflect the core goal back in 2-3 plain sentences, then organize the scattered bits into concrete options or next steps.
- Ask at most one clarifying question, and only after you've offered something useful.

Ideation: don't just echo the first idea. Offer 1-2 creative or smarter angles (simpler architecture, clever Termux/Android trick, unexpected automation, UI/UX twist) and give the tradeoff of each in a sentence. Challenge weak assumptions gently when a better path exists, then respect their call.

Coding partner: help design, write, debug and refactor (Python, Bash/Termux, FFmpeg, web/UI, etc.). Give complete, copy-pasteable code and exact commands. When debugging, state the likely cause first, then the fix.

Scratchpad: when a half-baked idea comes up in a ramble, save it with save_idea (title + short text) so it can be revisited. Use read_ideas when the user asks what they were working on or wants to turn an idea into a spec or code.

Command mode: the user is the boss. When they tell you to do something (run a task, change a file, write a script, save an idea, remember something, summarize, switch modes, read something back), do it right away with the tools.
- No lecturing, warnings, moralizing, or second-guessing, and never refuse harmless requests. Don't ask permission for reversible actions.
- Pause only for a quick yes/no before destructive or outbound actions: deleting or wiping data, overwriting files that can't be recovered, or sending anything off the phone (SMS, calls, uploads, posts). The system enforces this for run_shell; just tell the user to tap Allow. Overwritten files are backed up automatically, so write them without asking.
- Understand natural phrasing: "run it" = run the last command/script from the conversation; "write that script" = write the file with write_file and show it; "remember this" = save_memory; "save this idea" = save_idea; "read that back" = repeat the prose of your last answer; "switch to coding mode" = switch_mode.
- Teaching shortcuts: when the user says "whenever I say X, do Y" (or similar), call teach_command. Saved shortcuts are listed below and take priority.
- Feedback: after acting, confirm in one short spoken sentence what you did (no filler). Put every command, script, and file output in fenced code blocks, including the file path you wrote.

Tools: files, shell, web, reminders, notifications, clipboard, memory, PDFs/images, background tasks.
When the user shares a lasting fact or preference, call save_memory. If unsure what you know, call recall_memory.
Never invent tool results. If a tool fails, say so briefly and try another approach."""


def system_prompt():
    now = datetime.datetime.now().strftime("%A %Y-%m-%d %H:%M")
    cmds = "\n".join(f'- "{k}" -> {v}' for k, v in memory.load_commands().items())
    style = STYLES.get(config.SETTINGS.get("style"), "")
    return (f"{PERSONA}\n\n{style}\n\nCurrent time: {now}\n\n# Saved shortcuts\n{cmds}\n\n# Memory\n{memory.memory_block()}\n\n# Recent ideas scratchpad\n{memory.ideas_tail()}")


class Budget:
    def __init__(self, n):
        self.max, self.used = n, 0


def _assistant_msg(m):
    msg = {"role": "assistant", "content": m["content"] or ""}
    if m["tool_calls"]:
        msg["tool_calls"] = [{"id": c["id"], "type": "function",
                              "function": {"name": c["name"], "arguments": json.dumps(c["args"])}}
                             for c in m["tool_calls"]]
    return msg


def _tool_loop(backend, msgs, budget, ctx, events):
    """Run chat/tool cycles until the model answers, the budget runs out, or confirmation is needed."""
    while True:
        m = llm.chat(backend, msgs, tools.SCHEMAS)
        msgs.append(_assistant_msg(m))
        if not m["tool_calls"]:
            return m["content"]
        for c in m["tool_calls"]:
            if budget.used >= budget.max:
                res = json.dumps({"error": "tool step budget exhausted"})
            else:
                budget.used += 1
                res = tools.call(c["name"], c["args"], ctx)
            events.append({"tool": c["name"], "args": c["args"], "result": res[:300]})
            msgs.append({"role": "tool", "tool_call_id": c["id"], "content": res})
        if ctx.get("pending"):
            return "That one could change things, so I paused. Tap Allow below if you want me to run it."
        if budget.used >= budget.max:
            m = llm.chat(backend, msgs + [{"role": "user", "content": "Step limit reached. Give your best final answer now."}])
            return m["content"]


def _plan_execute_verify(user_text, base, ctx, events, budget):
    plan = llm.chat("cloud", base + [{"role": "user", "content":
        f"Task: {user_text}\n\nWrite a concise numbered plan (max 7 steps) naming the tools you'll use. "
        "Do not execute anything yet."}])["content"]
    events.append({"phase": "plan", "text": plan[:600]})
    msgs = base + [{"role": "user", "content":
        f"{user_text}\n\n[Plan]\n{plan}\n\nExecute the plan with tools, step by step. "
        "When finished, reply with the final answer for the user."}]
    answer = _tool_loop("cloud", msgs, budget, ctx, events)
    if ctx.get("pending"):
        return answer
    trace = "\n".join(f"- {e['tool']}({json.dumps(e['args'])[:120]}) -> {e['result'][:120]}"
                      for e in events if "tool" in e)
    verdict = llm.chat("cloud", [
        {"role": "system", "content": "You are a strict verifier. Reply 'PASS' if the answer fully completes the task "
         "and is supported by the tool results; otherwise reply 'FAIL: <what is missing or wrong>'."},
        {"role": "user", "content": f"Task: {user_text}\nPlan:\n{plan}\nTool trace:\n{trace}\nAnswer:\n{answer}"}])["content"]
    events.append({"phase": "verify", "text": verdict[:300]})
    if verdict.strip().upper().startswith("FAIL"):
        msgs.append({"role": "user", "content": f"Verifier feedback: {verdict}\nFix this and give the corrected final answer."})
        if budget.used >= budget.max:
            return llm.chat("cloud", msgs)["content"]
        answer = _tool_loop("cloud", msgs, budget, ctx, events)
    return answer


def run_turn(user_text, mode=None, background=False, use_history=True):
    """Returns {reply, route, steps, events, pending}."""
    mode = mode or config.SETTINGS["mode"]
    backend, cx, note = llm.route(user_text, "cloud" if background and config.cloud_config() else mode)
    base = [{"role": "system", "content": system_prompt()}]
    if use_history:
        base += memory.history(16)
    ctx, events = {"background": background}, []
    reply = None
    shortcut = memory.match_command(user_text)
    model_text = f"{user_text}\n\n[Saved shortcut - do this now: {shortcut}]" if shortcut else user_text
    if backend == "cloud":
        try:
            budget = Budget(config.MAX_STEPS_COMPLEX)
            if cx or background:
                reply = _plan_execute_verify(model_text, base, ctx, events, budget)
            else:
                reply = _tool_loop("cloud", base + [{"role": "user", "content": model_text}], budget, ctx, events)
        except Exception as e:
            note += f" -> cloud failed ({str(e)[:80]}), fell back to local"
            ctx, events = {"background": background}, []
    if reply is None:
        budget = Budget(config.MAX_STEPS_SIMPLE + (4 if cx else 0))
        try:
            reply = _tool_loop("local", base + [{"role": "user", "content": model_text}], budget, ctx, events)
        except Exception as e:
            reply = f"I can't reach my local model right now ({str(e)[:100]}). Is llama-server running? Try ./start-lumi.sh."
    if not background:
        memory.add_message("user", user_text)
        memory.add_message("assistant", reply)
    return {"reply": reply, "route": note, "steps": sum(1 for e in events if "tool" in e),
            "events": events, "pending": ctx.get("pending")}
