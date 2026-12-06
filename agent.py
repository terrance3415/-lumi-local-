"""Agent loop: quick asks -> simple tool loop; complex asks -> Plan -> Execute -> Verify (max 15 tool steps)."""
import datetime
import json

import re

import config
import llm
import memory
import smarthome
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
- Understand natural phrasing: "run it" = run the last command/script from the conversation; "write that script" = write the file with write_file and show it; "remember this" = save_memory; "save this idea" = save_idea; "read that back" = repeat the prose of your last answer; "switch to coding mode" = switch_mode style coding; "switch to therapist mode" or "be my therapist" = switch_mode style therapist.
- Teaching shortcuts: when the user says "whenever I say X, do Y" (or similar), call teach_command. Saved shortcuts are listed below and take priority.
- Feedback: after acting, confirm in one short spoken sentence what you did (no filler). Put every command, script, and file output in fenced code blocks, including the file path you wrote.

Tools: files, shell, web, reminders, notifications, clipboard, memory, PDFs/images, background tasks, smart home (lights and thermostat), phone (open an app, scroll, and read on-screen text over wireless ADB). If phone fails as not connected, tell the user to re-run ./setup-phone-access.sh.
To draft an email in the user's voice, call draft_email_in_my_voice. That only saves a draft. You never send email.
When the user shares a lasting fact or preference, call save_memory. If unsure what you know, call recall_memory.
Passwords stay in the on-device Vault tab. You have no vault tool. Never ask them to read a password aloud, never put one in memory or the chat, and if they ask for a saved password tell them to open the Vault tab.
Never invent tool results. If a tool fails, say so briefly and try another approach."""


def system_prompt(style=None):
    now = datetime.datetime.now().strftime("%A %Y-%m-%d %H:%M")
    cmds = "\n".join(f'- "{k}" -> {v}' for k, v in memory.load_commands().items())
    chosen = style or config.SETTINGS.get("style")
    style_text = STYLES.get(chosen, "")
    samples = ""
    if chosen == "terrance_voice":
        from styles import terrance_samples
        samples = "# Voice samples\n" + terrance_samples()
    return (f"{PERSONA}\n\n{style_text}\n\n{samples}\n\nCurrent time: {now}\n\n# Saved shortcuts\n{cmds}\n\n# Memory\n{memory.memory_block()}\n\n# Recent ideas scratchpad\n{memory.ideas_tail()}")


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


def _tool_loop(backend, msgs, budget, ctx, events, model=None):
    """Run chat/tool cycles until the model answers, the budget runs out, or confirmation is needed."""
    while True:
        m = llm.chat(backend, msgs, tools.SCHEMAS, model=model)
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
            m = llm.chat(backend, msgs + [{"role": "user", "content": "Step limit reached. Give your best final answer now."}], model=model)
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


_PURE = re.compile(r"""(?ix)
    ^(?:please\s+)?
    (?:
        (?:switch|change|go|set)(?:\s+me)?(?:\s+to)?\s+
        |(?:enter|enable|start|use)\s+
        |be\s+(?:my\s+)?
        |act\s+as\s+(?:my\s+)?
        |i\s+(?:want|need)(?:\s+you\s+to\s+be)?\s+(?:a\s+)?(?:my\s+)?
    )
    (?P<w>coding|brainstorm|brief|default|normal|therapist|supportive|check-?in|local|cloud|auto)
    (?:\s+mode)?(?:\s+please)?\s*$
""")
_LEAD = re.compile(r"""(?ix)
    ^(?:please\s+)?
    (?:(?:switch|change|go)(?:\s+to)?\s+|be\s+(?:my\s+)?)
    (?P<w>coding|brainstorm|brief|default|normal|therapist|supportive|check-?in)
    (?:\s+mode)?\b
""")
_VAULT = re.compile(
    r"(?i)^(?:please\s+)?(?:(?:open|show|unlock|lock)\s+(?:the\s+)?(?:password\s+)?vault[.!]?"
    r"|(?:what(?:'s| is)|show|tell me|give me|read)\s+(?:me\s+)?my\b.+\bpasswords?[.!]?)(?:\s+please)?\s*$"
)
_STYLE_WORD = {"therapist": "therapist", "supportive": "therapist", "checkin": "therapist",
               "coding": "coding", "brainstorm": "brainstorm", "brief": "brief", "default": "default", "normal": "default"}
_ROUTE_WORD = {"local": "local", "cloud": "cloud", "auto": "auto"}
_ACK = {
    "therapist": "I'm here, and we can go slow. What's on your mind?",
    "coding": "Coding mode is on. What are we building?",
    "brainstorm": "Brainstorm mode is on. Tell me the rough idea.",
    "brief": "I'll keep it short.",
    "default": "Back to the usual. What's up?",
    "local": "Staying on the local model.",
    "cloud": "Cloud routing is on when the network is up.",
    "auto": "Auto routing is on.",
}


def _word(w):
    return re.sub(r"[\s-]+", "", (w or "").lower())


def _finish(user_text, reply, route, background, events=None, pending=None, steps=0):
    reply = reply or "Okay."
    if not background:
        memory.add_message("user", user_text)
        memory.add_message("assistant", reply)
    return {"reply": reply, "route": route, "steps": steps, "events": events or [],
            "pending": pending, "style": config.SETTINGS["style"]}


def _try_direct(src):
    """Run a mode switch, vault reminder, or smart-home command without the model. None if it isn't one."""
    if not src:
        return None
    text = str(src).strip()
    if _VAULT.match(text):
        return {"reply": "Open the Vault tab and unlock it there. I never see or speak those passwords.",
                "route": "direct", "events": [], "steps": 0}
    m = _PURE.match(text)
    if m:
        w = _word(m.group("w"))
        if w in _ROUTE_WORD:
            config.SETTINGS["mode"] = _ROUTE_WORD[w]
            return {"reply": _ACK[_ROUTE_WORD[w]], "route": "direct",
                    "events": [{"tool": "switch_mode", "args": {"route": _ROUTE_WORD[w]}, "result": "ok"}], "steps": 1}
        style = _STYLE_WORD.get(w)
        if style:
            config.SETTINGS["style"] = style
            return {"reply": _ACK[style], "route": "direct",
                    "events": [{"tool": "switch_mode", "args": {"style": style}, "result": "ok"}], "steps": 1}
    home = smarthome.match_direct(text)
    if home:
        res = smarthome.execute(home)
        say = res.get("say") or "Okay."
        shown = {k: v for k, v in home.items() if v is not None}
        return {"reply": say, "route": "direct:smarthome",
                "events": [{"tool": "smarthome", "args": shown, "result": say[:300]}], "steps": 1}
    return None


def _maybe_style(src):
    m = _LEAD.match(str(src or "").strip())
    if not m:
        return
    style = _STYLE_WORD.get(_word(m.group("w")))
    if style:
        config.SETTINGS["style"] = style


def _vision_turn(user_text, image, background, use_history):
    backend, note = llm.vision_backend()
    stored = user_text + "\n[shared a screen frame]"
    if backend is None:
        return _finish(stored, note, "vision:unavailable", background)
    if backend == "cloud" and not llm.is_online():
        if config.env("LOCAL_VISION").strip().lower() in {"1", "true", "yes", "on"}:
            backend, note = "local", "local vision"
        else:
            return _finish(stored, "You look offline, so I can't reach the vision model. " + llm.VISION_HELP,
                           "vision:offline", background)
    base = [{"role": "system", "content": system_prompt()}]
    if use_history:
        base += memory.history(16)
    content = [{"type": "text", "text": user_text}, {"type": "image_url", "image_url": {"url": image}}]
    ctx, events = {"background": background}, []
    try:
        reply = _tool_loop(backend, base + [{"role": "user", "content": content}], Budget(config.MAX_STEPS_SIMPLE),
                           ctx, events, model=config.env("VISION_MODEL") or None)
    except Exception as e:
        reply = f"I couldn't reach the vision model ({str(e)[:140]}). {llm.VISION_HELP}"
    return _finish(stored, reply, note, background, events, ctx.get("pending"), sum(1 for e in events if "tool" in e))


def run_turn(user_text, mode=None, background=False, use_history=True, image=None, local_only=False, style=None):
    """Returns {reply, route, steps, events, pending, style}."""
    mode = mode or config.SETTINGS["mode"]
    shortcut = None if background else memory.match_command(user_text)
    if not image:
        if shortcut:
            hit = _try_direct(shortcut)
            if hit:
                return _finish(user_text, hit["reply"], hit["route"], background, hit["events"], steps=hit["steps"])
            _maybe_style(shortcut)
        else:
            hit = _try_direct(user_text)
            if hit:
                return _finish(user_text, hit["reply"], hit["route"], background, hit["events"], steps=hit["steps"])
            _maybe_style(user_text)
    if image:
        return _vision_turn(user_text, image, background, use_history)
    if local_only:
        backend, cx, note = "local", llm.is_complex(user_text), "local (worker)"
    else:
        backend, cx, note = llm.route(user_text, "cloud" if background and config.cloud_config() else mode)
    base = [{"role": "system", "content": system_prompt(style)}]
    if use_history:
        base += memory.history(16)
    ctx, events = {"background": background}, []
    reply = None
    model_text = f"{user_text}\n\n[Saved shortcut - do this now: {shortcut}]" if shortcut else user_text
    if backend == "cloud":
        try:
            budget = Budget(config.MAX_STEPS_COMPLEX)
            if cx or background:
                reply = _plan_execute_verify(model_text, base, ctx, events, budget)
            else:
                reply = _tool_loop("cloud", base + [{"role": "user", "content": model_text}], budget, ctx, events)
        except Exception as e:
            note += f" -> cloud failed ({str(e)[:260]}), fell back to local"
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
            "events": events, "pending": ctx.get("pending"), "style": config.SETTINGS["style"]}
