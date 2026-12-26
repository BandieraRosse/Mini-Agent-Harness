"""Opt-in session goals. Only the user sets the objective and budgets."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import re
import threading
import time


STATUSES = {"active": "执行中", "paused": "已暂停", "complete": "已完成",
            "blocked": "受阻", "budget_limited": "预算已到"}
CONTINUE = ("The goal has no accepted completion audit. Check the original requirements "
            "against the current state. Continue unfinished work. Otherwise call update_goal "
            "alone with complete and concrete verification evidence, or blocked and the "
            "specific external prerequisite. Then give the final answer.")


@dataclass(frozen=True)
class Options:
    resume: bool = False
    until: int | None = None
    tokens: int | None = None
    check: str | None = None


class GoalPause(Exception):
    """Stop at a request boundary and retain the session for explicit resumption."""


def deadline(value):
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("请用本地 24 小时时间 HH:MM，例如 09:00。")
    now = datetime.now()
    target = now.replace(hour=int(value[:2]), minute=int(value[3:]), second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return int(target.timestamp())


def active(session):
    goal = session.data.get("goal") if session is not None else None
    return goal if goal and goal["status"] == "active" else None


def check_command(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 2000
            or re.search(r"[\x00-\x1f\x7f]", value)):
        raise ValueError("Invalid goal check. 请提供不超过 2000 字符的单行验收命令。")
    return value.strip()


def restore(data, live):
    goal = data.get("goal")
    if goal is None:
        return
    if not isinstance(goal, dict) or not isinstance(goal.get("status"), str) or goal["status"] not in STATUSES:
        raise ValueError("Invalid saved goal")
    for field, size in (("objective", 8000), ("evidence", 1200)):
        if not isinstance(goal.get(field), str) or len(goal[field]) > size:
            raise ValueError("Invalid goal text")
    _validate_numbers(goal, len(data["messages"]))
    if "check" in goal:
        check_command(goal["check"])
        if type(goal.get("passed", False)) is not bool:
            raise ValueError("Invalid goal check result")
    if not live and goal["status"] == "active":
        goal["status"] = "paused"


def _validate_numbers(goal, size):
    for field in ("origin", "start", "used", "until", "tokens", "audit_from"):
        value = goal.get(field)
        if value is None and field in ("until", "tokens"):
            continue
        if type(value) is not int or not 0 <= value <= 2**53:
            raise ValueError("Invalid goal budget or starting message")
    if not goal["objective"].strip() or not goal["origin"] <= goal["start"] < size:
        raise ValueError("Invalid goal objective or starting message")
    if goal.get("until") is not None and goal["until"] > 32_503_680_000:
        raise ValueError("Invalid goal deadline")
    if type(goal.get("missing", False)) is not bool or goal["audit_from"] > size:
        raise ValueError("Invalid goal checkpoint")


def account(session, counts):
    if goal := active(session):
        for name in ("prompt", "completion"):
            if counts[name] is None:
                goal["missing"] = True
            else:
                goal["used"] += counts[name]


def limit(goal):
    if goal.get("until") is not None and time.time() >= goal["until"]:
        return "已到截止时间"
    if goal.get("tokens") is not None:
        if goal.get("missing"):
            return "缺少用量，无法核对 token 预算"
        if goal["used"] >= goal["tokens"]:
            return "已到 token 预算"
    return None


def check(session):
    if not (goal := active(session)):
        return
    if reason := limit(goal):
        raise GoalPause(reason)
    # An accepted third-round audit earns one final reply. Repeating it
    # cannot grant another extension without intervening work.
    rounds = 4 if decision(session) else 3
    if _only_status_updates(session.messages, goal["audit_from"], rounds):
        raise GoalPause("连续多轮只更新计划或目标，已暂停以避免空转。")


def _only_status_updates(messages, start, rounds):
    """Count only uninterrupted administrative rounds, never real work or job polling."""
    end = len(messages)
    for _ in range(rounds):
        while end > start and messages[end - 1]["role"] == "tool":
            end -= 1
        if end <= start:
            return False
        calls = messages[end - 1].get("tool_calls")
        if not calls or any(c["function"]["name"] not in ("update_goal", "update_plan") for c in calls):
            return False
        end -= 1
    return True


def summary(goal):
    usage = f"{goal['used']:,}" + ("+未知" if goal.get("missing") else "")
    if goal.get("tokens") is not None:
        usage += f" / {goal['tokens']:,}"
    parts = [STATUSES[goal["status"]], f"{usage} tokens"]
    if goal.get("until") is not None:
        parts.append(datetime.fromtimestamp(goal["until"]).strftime("截止 %m-%d %H:%M"))
    if goal.get("check"):
        parts.append("命令已通过" if goal.get("passed") else "命令待通过")
    return " · ".join(parts)


def context(session):
    """Keep the contract in the user role. It survives replacement of the active history."""
    goal = active(session)
    if not goal:
        return []
    text = ("MiniAgent runtime: Pursue the user's goal across checkpoints. Verify all requirements "
            "before finishing. Call update_goal alone with status complete or blocked and evidence "
            "before the final answer. A checkpoint does not change permissions.")
    if goal.get("until") is not None:
        text += " Local deadline: " + datetime.fromtimestamp(goal["until"]).isoformat() + "."
    if goal.get("tokens") is not None:
        text += f" Total input plus output budget: {goal['tokens']} tokens."
    if goal.get("check"):
        text += ("\nTo complete, after edits, other commands and required jobs, use run_command "
                 "with cwd '.', purpose task and exactly this user-specified command (JSON string): "
                 + json.dumps(goal["check"], ensure_ascii=False)
                 + ". Observe exit 0. A new command, edit, follow-up or resume requires a fresh check.")
    if session.data.get("summary") or goal["audit_from"] != goal["origin"]:
        text += "\nUser objective: " + json.dumps(goal["objective"], ensure_ascii=False)
    return [{"role": "user", "content": text}]


def invalidate_check(session):
    if (goal := active(session)) and goal.get("check"):
        goal.pop("check_job", None)
        goal["passed"] = False


def budget_notice(session, number, rounds):
    """Report only explicit limits, at milestones or when close to a boundary."""
    goal = active(session) or {}
    remaining = []
    if rounds and (number in (1, 1 + rounds // 3, 1 + 2 * rounds // 3) or rounds - number < 3):
        count = rounds - number + 1
        remaining.append(f"{count} model {'reply' if count == 1 else 'replies'} including this one")
    if goal.get("until"):
        seconds = max(0, int(goal["until"] - time.time()))
        if seconds <= 180 or (number - 1) % 10 == 0:
            remaining.append(f"about {seconds}s until the deadline")
    if goal.get("tokens"):
        tokens = goal["tokens"] - goal["used"]
        if tokens * 5 <= goal["tokens"] or (number - 1) % 10 == 0:
            remaining.append(f"{tokens} input + output tokens (includes cached input)")
    if not remaining:
        return ""
    note = "MiniAgent runtime: Remaining this run: " + ", ".join(remaining) + ". "
    note += "Reserve time for verification and a final answer. Report unfinished work honestly."
    if goal and needs_audit(session):
        note += " A goal audit and final answer take separate replies."
    return note


def observe(session, function, result):
    """Use live process results only. Never execute or replay a saved command."""
    if not (goal := active(session)) or not goal.get("check"):
        return
    name = function.get("name")
    if name in {"edit_file", "write_file", "run_command"}:
        invalidate_check(session)
    if not result.get("job_id") or result.get("purpose") != "task":
        return
    if name == "run_command" and not session.data["active_turn"]["jobs"]:
        args = json.loads(function["arguments"])
        if (args.get("command") == goal["check"] and (args.get("cwd") or ".") == "."
                and not args.get("sudo")):
            goal["check_job"] = result["job_id"]
    if result["job_id"] == goal.get("check_job") and result.get("complete"):
        goal.pop("check_job")
        goal["passed"] = result.get("ok") is True and result.get("exit_code") == 0


def checkpoint(session, status, evidence):
    goal = active(session)
    evidence = session.redact(evidence.strip())
    if not 1 <= len(evidence) <= 1200:
        raise ValueError("Give concrete verification, progress or a blocker in 1–1200 characters.")
    if status != "active":
        if session.data["active_turn"]["jobs"]:
            raise ValueError("Observe required job results before reporting goal completion or a blocker.")
        calls = session.messages[-1].get("tool_calls", [])
        if len(calls) != 1 or calls[0]["function"]["name"] != "update_goal":
            raise ValueError("Report a terminal goal status in a separate call after verifying the work.")
        if status == "complete" and goal.get("check") and not goal.get("passed"):
            raise ValueError("Missing passing goal check. Run the exact user-specified command as the "
                             "last command from '.' without sudo and observe exit 0, or explain a blocker.")
    goal["evidence"] = evidence
    return {"ok": True, "status": status, "used_tokens": goal["used"],
            "next_action": "Continue working." if status == "active" else "Give your final answer now."}


def decision(session, *, after_final=False):
    """Only the immediately preceding successful, standalone tool result can authorize closure."""
    messages = session.messages
    end = len(messages) - int(after_final)
    if end < session.data["goal"]["audit_from"] + 2 or messages[end - 1]["role"] != "tool":
        return None
    calls = messages[end - 2].get("tool_calls") or []
    if len(calls) != 1 or calls[0]["function"]["name"] != "update_goal":
        return None
    result = json.loads(messages[end - 1]["content"])
    if result.get("ok") and result.get("status") in ("complete", "blocked"):
        return result["status"]
    return None


def needs_audit(session):
    return bool(active(session) and not decision(session))


def finish(session):
    if goal := active(session):
        goal["status"] = decision(session, after_final=True) or "paused"


def _objective(session, prompt, resume):
    current = session.data.get("goal")
    if resume:
        if not current or current["status"] == "complete":
            raise ValueError("没有待恢复的目标。")
        return dict(current)
    if current and current["status"] != "complete":
        raise ValueError("已有未完成目标。用 /goal resume 继续，或 /goal clear 后再设置。")
    objective = session.redact((prompt or "").strip())
    if not 1 <= len(objective) <= 8000:
        raise ValueError("目标需为 1–8000 个字符。长验收清单可在目标中引用文件。")
    return dict(objective=objective, evidence="", used=0, origin=len(session.messages))


def _prepare(agent, prompt, options):
    session = agent.session
    if not agent.tools.permitted("update_goal"):
        raise ValueError("当前 Agent 的工具范围未包含 update_goal。")
    goal = _objective(session, prompt, options.resume)
    if options.check is not None:
        if options.resume:
            raise ValueError("恢复时沿用原验收命令。")
        goal["check"] = check_command(options.check)
        if session.redact(goal["check"]) != goal["check"]:
            raise ValueError("验收命令含敏感内容，请改用不含密钥的命令。")
    if "check" in goal:
        goal.pop("check_job", None)
        goal["passed"] = False
    for key, value in (("until", options.until), ("tokens", options.tokens)):
        if value is not None:
            goal[key] = value
    if reason := limit(goal):
        if goal.get("tokens") and goal.get("missing"):
            raise ValueError("缺少用量，无法核对累计预算。用 /goal clear 后可另设目标。")
        raise ValueError(f"{reason}。请用 /goal resume 设置新的截止时间或总预算。")
    if options.resume:
        prompt = (None if _resume_turn(agent, goal["start"]) else
                  "MiniAgent runtime: Resume the saved goal. Recheck the current state before acting.")
    if prompt is not None:
        goal["start"] = len(session.messages)
    goal.update(status="active", audit_from=len(session.messages))
    return goal, prompt


def _resume_turn(agent, start):
    """A detour may have parked this goal's unobserved jobs behind another task."""
    if start == agent.continuation_start():
        return True
    data = agent.session.data
    paused = list(data.get("paused_turns", []))
    target = next((t for t in paused if t.get("start") == start and t.get("jobs")), None)
    if not target:
        return False
    paused.remove(target)
    if (previous := data.get("active_turn")) and previous.get("jobs"):
        paused.append({**previous, "status": data["status"]})
    data.update(active_turn={k: v for k, v in target.items() if k != "status"},
                paused_turns=paused, status=target["status"])
    return True


def continuing(agent):
    goal = agent.session.data.get("goal")
    return bool(goal and goal["status"] != "complete" and agent.continuation_start() == goal["start"])


@contextmanager
def _alarm(agent, until):
    """Interrupt retry waits and established reads via the existing pause mechanism."""
    if until is None:
        yield
        return
    ui, client, manager = agent.ui, agent.client, agent.tools.process_manager
    saved = ui._cancel_event, getattr(client, "cancel_event", None), getattr(manager, "cancel_event", None)
    reconnect = getattr(client, "persistent_reconnect", False)
    event = ui._cancel_event or threading.Event()
    ui._cancel_event = client.cancel_event = manager.cancel_event = event

    def expire():
        if ui.editor is not None and ui._cancel:
            ui._cancel(keep_jobs=True)
        else:
            event.set()
            client.cancel()

    timer = threading.Timer(max(0, until - time.time()), expire)
    timer.daemon = True
    timer.start()
    try:
        if getattr(client.config, "max_retries", 0) > 0:
            client.persistent_reconnect = True
        yield
    finally:
        timer.cancel()
        timer.join()
        ui._cancel_event, client.cancel_event, manager.cancel_event = saved
        client.persistent_reconnect = reconnect


def pursue(agent, prompt, options, **kwargs):
    session = agent.session
    previous = session.data.get("goal")
    goal, prompt = _prepare(agent, prompt, options)
    session.data["goal"] = goal
    agent.ui.notice("目标 · " + summary(goal))
    try:
        with _alarm(agent, goal.get("until")):
            agent.run(prompt, **kwargs)
    except GoalPause as error:
        agent.ui.notice(str(error))
    except KeyboardInterrupt:
        if agent.ui.editor is not None or not limit(goal):
            raise
    finally:
        if goal["start"] >= len(session.messages):
            session.data.pop("goal", None)
            if previous:
                session.data["goal"] = previous
        elif goal["status"] == "active":
            goal["status"] = "budget_limited" if limit(goal) else "paused"
            session.save()
        if goal["status"] != "active":
            agent.ui.notice("目标 · " + summary(goal))
    return goal["status"] == "complete"
