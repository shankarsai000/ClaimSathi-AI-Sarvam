#!/usr/bin/env python3
"""
ClaimSathi AI Phase 2 Execution Tracker & Interactive Dashboard Generator.

Single deterministic CLI managing:
- phase2_tracker/status.json       (Canonical source of truth)
- phase2_tracker/STATUS.md         (Markdown checklist for agents & PRs)
- phase2_tracker/dashboard.html    (Offline-first interactive browser Mission Control)

Zero third-party dependencies (Python stdlib only).
"""

from __future__ import annotations

import argparse
import html
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TRACKER_DIR = Path(__file__).resolve().parent
REPO_ROOT = TRACKER_DIR.parent
DEFAULT_STATE_FILE = TRACKER_DIR / "status.json"

STATUS_ICONS = {
    "pending": "[ ] Pending",
    "in_progress": "[~] In Progress",
    "done": "[x] Done",
    "blocked": "[!] Blocked",
    "deferred": "[-] Deferred",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_state(state_path: Path) -> Dict[str, Any]:
    if not state_path.exists():
        raise FileNotFoundError(f"State file not found: {state_path}")
    return json.loads(state_path.read_text(encoding="utf-8"))


def save_state(state: Dict[str, Any], state_path: Path) -> None:
    state["last_updated"] = utc_now_iso()
    recompute_derived_fields(state)
    state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def find_prompt(state: Dict[str, Any], prompt_id: str) -> Dict[str, Any]:
    for p in state.get("prompts", []):
        if str(p.get("id")) == str(prompt_id):
            return p
    valid = ", ".join(p["id"] for p in state.get("prompts", []))
    raise ValueError(f"Unknown prompt ID '{prompt_id}'. Valid IDs: {valid}")


def find_stage(state: Dict[str, Any], stage_id: int) -> Dict[str, Any]:
    for s in state.get("stages", []):
        if int(s.get("stage_id")) == int(stage_id):
            return s
    raise ValueError(f"Unknown stage ID '{stage_id}'. Valid IDs: 0..5")


def recompute_derived_fields(state: Dict[str, Any]) -> None:
    for st in state.get("stages", []):
        criteria = st.get("exit_gate_criteria", [])
        if criteria and all(bool(c.get("passed")) for c in criteria):
            st["gate_status"] = "passed"
        else:
            st["gate_status"] = "open"

    active = next((p for p in state.get("prompts", []) if p.get("status") == "in_progress"), None)
    if not active:
        active = next((p for p in state.get("prompts", []) if p.get("status") == "pending"), None)
    if active:
        state["current_stage"] = active["stage"]
    elif state.get("prompts"):
        state["current_stage"] = state["prompts"][-1]["stage"]


def compute_metrics(state: Dict[str, Any]) -> Dict[str, Any]:
    prompts = state.get("prompts", [])
    done_prompts = [p for p in prompts if p.get("status") == "done"]
    in_prog_prompts = [p for p in prompts if p.get("status") == "in_progress"]
    blocked_prompts = [p for p in prompts if p.get("status") == "blocked"]
    deferred_prompts = [p for p in prompts if p.get("status") == "deferred"]

    all_work_items: set[str] = set()
    done_work_items: set[str] = set()
    for p in prompts:
        for w in p.get("work_items", []):
            if w.startswith("S") and "." in w and "Hotfix" not in w:
                all_work_items.add(w)
                if p.get("status") == "done":
                    done_work_items.add(w)

    prompt_status_map = {p["id"]: p["status"] for p in prompts}
    gaps = state.get("gaps_catalog", [])
    closed_gaps = 0
    in_prog_gaps = 0
    gap_rows = []
    for g in gaps:
        cp = g.get("closing_prompts", [])
        statuses = [prompt_status_map.get(pid, "pending") for pid in cp]
        if statuses and all(s in ("done", "deferred") for s in statuses) and any(s == "done" for s in statuses):
            g_status = "CLOSED"
            closed_gaps += 1
        elif any(s in ("done", "in_progress") for s in statuses):
            g_status = "IN_PROGRESS"
            in_prog_gaps += 1
        else:
            g_status = "OPEN"
        gap_rows.append({**g, "computed_status": g_status, "prompt_statuses": statuses})

    stages = state.get("stages", [])
    passed_gates = sum(1 for s in stages if s.get("gate_status") == "passed")

    return {
        "total_prompts": len(prompts),
        "done_prompts": len(done_prompts),
        "in_progress_prompts": len(in_prog_prompts),
        "blocked_prompts": len(blocked_prompts),
        "deferred_prompts": len(deferred_prompts),
        "total_work_items": len(all_work_items) or 51,
        "done_work_items": len(done_work_items),
        "total_gaps": len(gaps),
        "closed_gaps": closed_gaps,
        "in_progress_gaps": in_prog_gaps,
        "total_stages": len(stages),
        "passed_gates": passed_gates,
        "gap_rows": gap_rows,
    }


def resolve_next_pointer(state: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    prompts = state.get("prompts", [])
    done_list = [p for p in prompts if p.get("status") == "done"]
    last_done = done_list[-1] if done_list else None

    in_prog = next((p for p in prompts if p.get("status") == "in_progress"), None)
    next_pending = next((p for p in prompts if p.get("status") == "pending"), None)
    target = in_prog or next_pending

    prior_open_gates: List[Dict[str, Any]] = []
    if target:
        target_stage = int(target["stage"])
        for st in state.get("stages", []):
            if int(st["stage_id"]) < target_stage and st.get("gate_status") != "passed":
                open_items = [c for c in st.get("exit_gate_criteria", []) if not c.get("passed")]
                if open_items:
                    prior_open_gates.append({"stage": st, "open_criteria": open_items})

    return last_done, target, prior_open_gates


def recent_git_log(limit: int = 5) -> List[str]:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "log", f"-n{limit}", "--oneline"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        return [line.strip() for line in out.splitlines() if line.strip()]
    except Exception:
        return []


def current_git_head_short() -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
    except Exception:
        return "uncommitted"


def append_history(state: Dict[str, Any], event: str, target_id: str, actor: str, detail: str) -> None:
    history = state.setdefault("history", [])
    history.append({
        "timestamp": utc_now_iso(),
        "event": event,
        "target_id": target_id,
        "actor": actor,
        "detail": detail,
    })


def generate_status_markdown(state: Dict[str, Any]) -> str:
    metrics = compute_metrics(state)
    last_done, target, prior_open_gates = resolve_next_pointer(state)
    prompts = state.get("prompts", [])
    stages = state.get("stages", [])

    lines: List[str] = []
    lines.append("# ClaimSathi AI — Phase 2 Execution Status & Agent Checkpoint")
    lines.append("")
    lines.append("> **Auto-generated from [`status.json`](./status.json)** via [`update_status.py`](./update_status.py). Do NOT hand-edit without running `sync`.")
    lines.append(f"> **Interactive Browser Dashboard:** Open [`dashboard.html`](./dashboard.html) · **Full Roadmap & Prompts:** [`../PHASE2_FIX_AND_BUILD_PLAN_README.md`](../PHASE2_FIX_AND_BUILD_PLAN_README.md)")
    lines.append(f"> **Last Updated (UTC):** `{state.get('last_updated')}` · **Baseline Tag Target:** `{state.get('baseline_commit')}`")
    lines.append("")
    lines.append("## Progress Snapshot")
    lines.append(f"- **Prompts Completed:** `{metrics['done_prompts']} / {metrics['total_prompts']}` (`{metrics['in_progress_prompts']}` in progress, `{metrics['blocked_prompts']}` blocked, `{metrics['deferred_prompts']}` deferred)")
    lines.append(f"- **Work Items Covered (`S0.1`–`S5.7`):** `{metrics['done_work_items']} / {metrics['total_work_items']}`")
    lines.append(f"- **Gap Register (`G-01`–`G-21`):** `{metrics['closed_gaps']} CLOSED` / `{metrics['in_progress_gaps']} IN PROGRESS` / `{metrics['total_gaps'] - metrics['closed_gaps'] - metrics['in_progress_gaps']} OPEN`")
    lines.append(f"- **Stage Exit Gates Passed:** `{metrics['passed_gates']} / {metrics['total_stages']}`")
    lines.append("")

    lines.append("## Next Step Pointer (For Any Resuming Agent)")
    if last_done:
        lines.append(f"- **Last Completed:** `Prompt {last_done['id']}` — {last_done['title']} (`{last_done.get('completed_at')}` · commit `{last_done.get('commit_sha') or 'pending'}`)")
        if last_done.get("tests_passed"):
            lines.append(f"  - **Verified Tests:** {last_done['tests_passed']}")
    else:
        lines.append("- **Last Completed:** *None yet — Phase 2 execution has not started.*")

    if target:
        mode = "RESUME IN-PROGRESS PROMPT" if target["status"] == "in_progress" else "START NEXT PENDING PROMPT"
        st = find_stage(state, target["stage"])
        lines.append(f"- **Action Required ({mode}):** **`Prompt {target['id']}`** — {target['title']}")
        lines.append(f"  - **Stage:** Stage {st['stage_id']} ({st['name']}, `{st['weeks']}`) · **Branch:** `{st['branch']}`")
        lines.append(f"  - **Work Items:** `{', '.join(target['work_items'])}` · **Gaps:** `{', '.join(target['gaps'])}`")
        lines.append(f"  - **README Section:** Search `PHASE2_FIX_AND_BUILD_PLAN_README.md` for `{target['readme_heading']}`")
        lines.append(f"  - **Suggested Commit:** `{target['suggested_commit']}`")
    else:
        lines.append("- **Action Required:** All 26 prompts are complete! Verify Stage 5 Exit Gate (`Section 8.1`).")

    if prior_open_gates:
        lines.append("")
        lines.append("> [!WARNING]")
        lines.append("> **Open Stage Exit Gate(s) Before Current Target:**")
        for g in prior_open_gates:
            st = g["stage"]
            lines.append(f"> - Stage {st['stage_id']} ({st['name']}) still has {len(g['open_criteria'])} open exit-gate item(s).")

    lines.append("")
    lines.append("## Stage Overview & Exit Gates")
    lines.append("| Stage | Name | Weeks | Prompts Done | Exit Gate Status | Branch |")
    lines.append("|---|---|---|---|---|---|")
    for st in stages:
        st_prompts = [p for p in prompts if p["stage"] == st["stage_id"]]
        st_done = sum(1 for p in st_prompts if p["status"] == "done")
        crit = st.get("exit_gate_criteria", [])
        crit_done = sum(1 for c in crit if c.get("passed"))
        gate_lbl = f"PASSED ({crit_done}/{len(crit)})" if st.get("gate_status") == "passed" else f"OPEN ({crit_done}/{len(crit)})"
        lines.append(f"| Stage {st['stage_id']} | {st['name']} | {st['weeks']} | {st_done}/{len(st_prompts)} | `{gate_lbl}` | `{st['branch']}` |")

    lines.append("")
    lines.append("## Master Prompt Checklist (26 Prompts)")
    for st in stages:
        st_prompts = [p for p in prompts if p["stage"] == st["stage_id"]]
        lines.append("")
        lines.append(f"### Stage {st['stage_id']} — {st['name']} ({st['weeks']})")
        lines.append("| Prompt | Status | Work Items | Gaps | Title | Commit | Verified Tests |")
        lines.append("|---|---|---|---|---|---|---|")
        for p in st_prompts:
            icon = STATUS_ICONS.get(p["status"], p["status"])
            wi = ", ".join(p["work_items"])
            gp = ", ".join(p["gaps"])
            sha = f"`{p['commit_sha']}`" if p.get("commit_sha") else "-"
            tst = (p.get("tests_passed") or "-").replace("|", "/")
            lines.append(f"| `{p['id']}` | {icon} | `{wi}` | `{gp}` | {p['title']} | {sha} | {tst} |")

        lines.append("")
        lines.append(f"**Stage {st['stage_id']} Exit Gate Criteria:**")
        for c in st.get("exit_gate_criteria", []):
            box = "x" if c.get("passed") else " "
            ev = f" *(Evidence: {c['evidence']})*" if c.get("evidence") else ""
            lines.append(f"- [{box}] `{c['id']}` {c['text']}{ev}")

    lines.append("")
    lines.append("## Live Gap Register Status (`G-01`–`G-21`)")
    lines.append("| Gap | Priority | Live Status | Target Stages | Closing Prompts | Summary |")
    lines.append("|---|---|---|---|---|---|")
    for g in metrics["gap_rows"]:
        st_str = ", ".join(str(x) for x in g["target_stages"])
        cp_str = ", ".join(f"`{pid}`" for pid in g["closing_prompts"])
        lines.append(f"| `{g['id']}` | {g['priority']} | `{g['computed_status']}` | {st_str} | {cp_str} | {g['summary']} |")

    lines.append("")
    lines.append("## Recent Execution History")
    hist = state.get("history", [])
    if not hist:
        lines.append("*No prompts executed yet. Run `python phase2_tracker/update_status.py start 0.1` when starting Stage 0.*")
    else:
        for h in hist[-20:][::-1]:
            lines.append(f"- `{h['timestamp']}` · **{h['event']}** (`{h['target_id']}` by `{h['actor']}`): {h['detail']}")
    lines.append("")
    return "\n".join(lines)


DASHBOARD_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>ClaimSathi AI — Phase 2 Fix & Build Tracker</title>
<style>
  :root {
    --bg: #0b1120;
    --bg-elev: #111a2e;
    --bg-card: #16213a;
    --bg-card-hover: #1b2847;
    --border: #253456;
    --text: #e6edf7;
    --text-muted: #93a4c3;
    --accent: #14b8a6;
    --accent-soft: rgba(20, 184, 166, 0.14);
    --blue: #3b82f6;
    --blue-soft: rgba(59, 130, 246, 0.15);
    --green: #22c55e;
    --green-soft: rgba(34, 197, 94, 0.14);
    --amber: #f59e0b;
    --amber-soft: rgba(245, 158, 11, 0.15);
    --red: #ef4444;
    --red-soft: rgba(239, 68, 68, 0.15);
    --slate: #64748b;
    --slate-soft: rgba(100, 116, 139, 0.2);
    --radius: 12px;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: system-ui, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: var(--sans);
    background: radial-gradient(circle at top right, #132242 0%, var(--bg) 52%);
    color: var(--text);
    line-height: 1.5;
    min-height: 100vh;
  }
  .container { max-width: 1320px; margin: 0 auto; padding: 24px 20px 64px; }
  header {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start;
    gap: 16px; border-bottom: 1px solid var(--border); padding-bottom: 20px; margin-bottom: 22px;
  }
  .brand-tag {
    display: inline-flex; align-items: center; gap: 8px;
    font-size: 12px; font-weight: 700; letter-spacing: 0.06em; text-transform: uppercase;
    color: var(--accent); background: var(--accent-soft); padding: 4px 10px; border-radius: 999px;
    border: 1px solid rgba(20, 184, 166, 0.35);
  }
  h1 { margin: 8px 0 4px; font-size: 26px; font-weight: 800; letter-spacing: -0.02em; }
  .subtitle { color: var(--text-muted); font-size: 14px; margin: 0; }
  .header-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  button {
    cursor: pointer; font-family: inherit; font-size: 13px; font-weight: 600;
    border-radius: 8px; padding: 8px 13px; border: 1px solid var(--border);
    background: var(--bg-card); color: var(--text); transition: all 0.15s ease;
  }
  button:hover { background: var(--bg-card-hover); border-color: #3a5080; }
  button.primary { background: var(--accent); color: #041311; border-color: var(--accent); }
  button.primary:hover { filter: brightness(1.08); }
  button.ghost-amber { border-color: rgba(245, 158, 11, 0.45); color: #fcd34d; background: var(--amber-soft); }
  .preview-banner {
    display: none; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;
    background: var(--amber-soft); border: 1px solid rgba(245, 158, 11, 0.45);
    color: #fde68a; padding: 10px 14px; border-radius: var(--radius); margin-bottom: 18px; font-size: 13px;
  }
  .preview-banner.visible { display: flex; }

  .kpi-grid {
    display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; margin-bottom: 18px;
  }
  @media (max-width: 900px) { .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 520px) { .kpi-grid { grid-template-columns: 1fr; } }
  .kpi-card {
    background: var(--bg-card); border: 1px solid var(--border); border-radius: var(--radius); padding: 16px;
  }
  .kpi-label { font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-muted); font-weight: 700; }
  .kpi-val { font-size: 28px; font-weight: 800; margin: 4px 0 6px; }
  .kpi-sub { font-size: 12px; color: var(--text-muted); }
  .progress-track {
    width: 100%; height: 8px; background: #0d1424; border-radius: 999px; overflow: hidden; margin-top: 8px;
    border: 1px solid var(--border);
  }
  .progress-fill { height: 100%; background: linear-gradient(90deg, var(--blue), var(--accent)); transition: width 0.25s ease; }

  .hero-next {
    background: linear-gradient(135deg, rgba(20, 184, 166, 0.14), rgba(59, 130, 246, 0.12));
    border: 1px solid rgba(20, 184, 166, 0.45);
    border-radius: var(--radius); padding: 18px 20px; margin-bottom: 20px;
    display: grid; grid-template-columns: 1fr auto; gap: 16px; align-items: center;
  }
  @media (max-width: 820px) { .hero-next { grid-template-columns: 1fr; } }
  .hero-eyebrow { font-size: 12px; font-weight: 700; color: var(--accent); text-transform: uppercase; letter-spacing: 0.06em; }
  .hero-title { font-size: 19px; font-weight: 800; margin: 4px 0 8px; }
  .hero-meta { display: flex; flex-wrap: wrap; gap: 8px; font-size: 12px; color: var(--text-muted); }
  .hero-actions { display: flex; flex-direction: column; gap: 8px; min-width: 240px; }

  .stage-tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; }
  .stage-tab {
    display: flex; flex-direction: column; align-items: flex-start; gap: 3px;
    padding: 9px 12px; border-radius: 10px; border: 1px solid var(--border);
    background: var(--bg-elev); color: var(--text); font-size: 12px; min-width: 145px;
  }
  .stage-tab.active { border-color: var(--accent); background: var(--accent-soft); }
  .stage-tab-top { display: flex; justify-content: space-between; width: 100%; font-weight: 700; gap: 8px; }
  .stage-tab-sub { color: var(--text-muted); font-size: 11px; }

  .toolbar {
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between;
    background: var(--bg-elev); border: 1px solid var(--border); border-radius: var(--radius);
    padding: 12px; margin-bottom: 18px;
  }
  .view-tabs { display: flex; gap: 6px; flex-wrap: wrap; }
  .view-btn.active { background: var(--blue); border-color: var(--blue); color: #fff; }
  .filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  input[type="search"], select {
    background: var(--bg-card); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 7px 10px; font-size: 13px; font-family: inherit;
  }
  input[type="search"] { min-width: 220px; }

  .pill {
    display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px;
    border-radius: 999px; font-size: 11px; font-weight: 700; border: 1px solid transparent;
  }
  .pill.pending { background: var(--slate-soft); color: #cbd5e1; border-color: rgba(148,163,184,0.3); }
  .pill.in_progress { background: var(--blue-soft); color: #93c5fd; border-color: rgba(59,130,246,0.4); }
  .pill.done { background: var(--green-soft); color: #86efac; border-color: rgba(34,197,94,0.4); }
  .pill.blocked { background: var(--red-soft); color: #fca5a5; border-color: rgba(239,68,68,0.45); }
  .pill.deferred { background: var(--amber-soft); color: #fde68a; border-color: rgba(245,158,11,0.4); }
  .pill.gate-passed { background: var(--green-soft); color: #86efac; border-color: rgba(34,197,94,0.4); }
  .pill.gate-open { background: var(--amber-soft); color: #fde68a; border-color: rgba(245,158,11,0.4); }
  .pill.p0 { background: var(--red-soft); color: #fca5a5; }
  .pill.p1 { background: var(--amber-soft); color: #fde68a; }
  .pill.p2 { background: var(--blue-soft); color: #93c5fd; }
  .pill.code { font-family: var(--mono); background: #0d1424; color: #a5b4fc; border-color: var(--border); }

  .stage-section {
    background: var(--bg-elev); border: 1px solid var(--border); border-radius: var(--radius);
    margin-bottom: 18px; overflow: hidden;
  }
  .stage-head {
    padding: 14px 18px; border-bottom: 1px solid var(--border); background: rgba(255,255,255,0.02);
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px;
  }
  .stage-head h2 { margin: 0; font-size: 16px; font-weight: 800; }
  .stage-desc { font-size: 12px; color: var(--text-muted); margin-top: 2px; }
  .gate-box {
    padding: 12px 18px; border-bottom: 1px solid var(--border); background: rgba(11, 17, 32, 0.55);
  }
  .gate-box summary { cursor: pointer; font-size: 13px; font-weight: 700; color: var(--text); }
  .gate-list { list-style: none; padding: 8px 0 0; margin: 0; display: grid; gap: 6px; }
  .gate-item {
    display: flex; align-items: flex-start; gap: 8px; font-size: 13px; color: var(--text-muted);
    padding: 4px 6px; border-radius: 6px;
  }
  .gate-item.passed { color: #bbf7d0; }
  .gate-item input { margin-top: 3px; accent-color: var(--green); }

  .prompt-list { padding: 14px 18px; display: grid; gap: 10px; }
  .prompt-card {
    background: var(--bg-card); border: 1px solid var(--border); border-radius: 10px;
    padding: 14px 16px; transition: border-color 0.15s ease;
  }
  .prompt-card.is-next { border-color: var(--accent); box-shadow: 0 0 0 1px rgba(20, 184, 166, 0.25); }
  .prompt-card.status-done { border-color: rgba(34, 197, 94, 0.38); }
  .prompt-top { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 10px; align-items: flex-start; }
  .prompt-title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .prompt-id { font-family: var(--mono); font-size: 13px; font-weight: 800; color: #fff; background: #1e293b; padding: 2px 8px; border-radius: 6px; border: 1px solid var(--border); }
  .prompt-title { font-size: 15px; font-weight: 700; }
  .prompt-badges { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .prompt-details {
    margin-top: 10px; padding-top: 10px; border-top: 1px dashed var(--border);
    font-size: 12px; color: var(--text-muted); display: grid; gap: 6px;
  }
  .cmd-box {
    font-family: var(--mono); font-size: 11px; background: #0a101e; border: 1px solid var(--border);
    padding: 7px 10px; border-radius: 6px; color: #93c5fd; overflow-x: auto; white-space: nowrap;
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
  }
  .status-select { font-size: 12px; padding: 4px 8px; font-weight: 700; }

  table { width: 100%; border-collapse: collapse; font-size: 13px; background: var(--bg-elev); border: 1px solid var(--border); border-radius: var(--radius); overflow: hidden; }
  th, td { padding: 10px 12px; text-align: left; border-bottom: 1px solid var(--border); vertical-align: top; }
  th { background: rgba(255,255,255,0.03); font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-muted); }
  .toast {
    position: fixed; bottom: 20px; right: 20px; background: #0f172a; border: 1px solid var(--accent);
    color: var(--text); padding: 10px 16px; border-radius: 10px; font-size: 13px; font-weight: 600;
    box-shadow: 0 10px 30px rgba(0,0,0,0.45); display: none; z-index: 999;
  }
  .toast.show { display: block; }
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <span class="brand-tag">ClaimSathi AI · Phase 2 Mission Control</span>
      <h1>Phase 2 Fix &amp; Build Execution Tracker</h1>
      <p class="subtitle">
        Baseline commit <code id="baselineRef">13f3db1</code> · Synced from <code>phase2_tracker/status.json</code> · Last updated <span id="lastUpdated"></span>
      </p>
    </div>
    <div class="header-actions">
      <button id="btnCopyResume" class="primary">Copy Auto-Resume Agent Prompt</button>
      <button id="btnDownloadJson">Export status.json</button>
      <button id="btnResetPreview" class="ghost-amber" style="display:none;">Reset Preview</button>
    </div>
  </header>

  <div id="previewBanner" class="preview-banner">
    <div>
      <strong>Interactive Browser Preview Mode:</strong> You modified checkmarks locally in the browser. To persist into Git &amp; <code>STATUS.md</code>, copy the generated CLI commands or export <code>status.json</code>.
    </div>
    <div style="display:flex; gap:8px;">
      <button id="btnCopyCliBatch">Copy CLI Commands</button>
      <button id="btnDownloadJsonBanner">Download status.json</button>
    </div>
  </div>

  <section class="kpi-grid" id="kpiGrid"></section>

  <section class="hero-next" id="heroNext"></section>

  <section class="stage-tabs" id="stageTabs"></section>

  <section class="toolbar">
    <div class="view-tabs">
      <button class="view-btn active" data-view="roadmap">Roadmap &amp; Prompts (26)</button>
      <button class="view-btn" data-view="gaps">Gap Register (G-01..G-21)</button>
      <button class="view-btn" data-view="history">Execution History</button>
    </div>
    <div class="filters">
      <input type="search" id="searchInput" placeholder="Search Prompt ID, G-##, S#.#, title..." />
      <select id="statusFilter">
        <option value="all">Status: All</option>
        <option value="pending">Pending</option>
        <option value="in_progress">In Progress</option>
        <option value="done">Done</option>
        <option value="blocked">Blocked</option>
        <option value="deferred">Deferred</option>
      </select>
      <select id="tierFilter">
        <option value="all">Cut Tier: All</option>
        <option value="never_cut">Never Cut</option>
        <option value="core">Core</option>
        <option value="partial_defer">Partial Defer</option>
        <option value="defer_first">Defer First</option>
      </select>
      <select id="extFilter">
        <option value="all">Dependencies: All</option>
        <option value="code_only">Pure Engineering</option>
        <option value="external">Needs External/Pilot</option>
      </select>
    </div>
  </section>

  <main id="mainContent"></main>
</div>
<div id="toast" class="toast"></div>

<script>
window.__PHASE2_STATUS__ = __STATE_JSON__;

(function () {
  const SAVED_STATE = JSON.parse(JSON.stringify(window.__PHASE2_STATUS__));
  let state = JSON.parse(JSON.stringify(window.__PHASE2_STATUS__));
  let pendingCliCommands = [];
  let activeStage = "all";
  let activeView = "roadmap";

  const els = {
    lastUpdated: document.getElementById("lastUpdated"),
    baselineRef: document.getElementById("baselineRef"),
    kpiGrid: document.getElementById("kpiGrid"),
    heroNext: document.getElementById("heroNext"),
    stageTabs: document.getElementById("stageTabs"),
    mainContent: document.getElementById("mainContent"),
    searchInput: document.getElementById("searchInput"),
    statusFilter: document.getElementById("statusFilter"),
    tierFilter: document.getElementById("tierFilter"),
    extFilter: document.getElementById("extFilter"),
    previewBanner: document.getElementById("previewBanner"),
    btnResetPreview: document.getElementById("btnResetPreview"),
    toast: document.getElementById("toast"),
  };

  function showToast(msg) {
    els.toast.textContent = msg;
    els.toast.classList.add("show");
    clearTimeout(window.__toastTimer);
    window.__toastTimer = setTimeout(() => els.toast.classList.remove("show"), 2600);
  }

  function copyText(text, label) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(() => showToast("Copied: " + label)).catch(() => fallbackCopy(text, label));
    } else {
      fallbackCopy(text, label);
    }
  }

  function fallbackCopy(text, label) {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    document.body.removeChild(ta);
    showToast("Copied: " + label);
  }

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function computeStats() {
    const prompts = state.prompts || [];
    const donePrompts = prompts.filter((p) => p.status === "done");
    const wiAll = new Set();
    const wiDone = new Set();
    for (const p of prompts) {
      for (const w of p.work_items || []) {
        if (w.startsWith("S") && w.includes(".") && !w.includes("Hotfix")) {
          wiAll.add(w);
          if (p.status === "done") wiDone.add(w);
        }
      }
    }
    const statusByPrompt = Object.fromEntries(prompts.map((p) => [p.id, p.status]));
    let gapsClosed = 0;
    const gapRows = (state.gaps_catalog || []).map((g) => {
      const stList = (g.closing_prompts || []).map((id) => statusByPrompt[id] || "pending");
      let cs = "OPEN";
      if (stList.length && stList.every((s) => s === "done" || s === "deferred") && stList.some((s) => s === "done")) {
        cs = "CLOSED";
        gapsClosed++;
      } else if (stList.some((s) => s === "done" || s === "in_progress")) {
        cs = "IN_PROGRESS";
      }
      return { ...g, computed_status: cs };
    });
    const stages = state.stages || [];
    const passedGates = stages.filter((s) => (s.exit_gate_criteria || []).every((c) => c.passed)).length;
    const nextPrompt = prompts.find((p) => p.status === "in_progress") || prompts.find((p) => p.status === "pending") || null;
    const lastDone = donePrompts.length ? donePrompts[donePrompts.length - 1] : null;
    return {
      totalPrompts: prompts.length,
      doneCount: donePrompts.length,
      wiTotal: wiAll.size || 51,
      wiDone: wiDone.size,
      gapsTotal: gapRows.length,
      gapsClosed,
      gapRows,
      passedGates,
      totalStages: stages.length,
      nextPrompt,
      lastDone,
    };
  }

  function markPreviewDirty(cliCmd) {
    if (cliCmd) pendingCliCommands.push(cliCmd);
    els.previewBanner.classList.add("visible");
    els.btnResetPreview.style.display = "inline-block";
  }

  function downloadStatusJson() {
    const blob = new Blob([JSON.stringify(state, null, 2) + "\n"], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "status.json";
    a.click();
    URL.revokeObjectURL(url);
    showToast("Downloaded status.json snapshot");
  }

  function render() {
    els.lastUpdated.textContent = state.last_updated || "-";
    els.baselineRef.textContent = state.baseline_commit || "13f3db1";
    const stats = computeStats();
    const pct = Math.round((stats.doneCount / Math.max(1, stats.totalPrompts)) * 100);

    els.kpiGrid.innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">Prompts Completed</div>
        <div class="kpi-val">${stats.doneCount} / ${stats.totalPrompts}</div>
        <div class="kpi-sub">${pct}% of Phase 2 build playbook</div>
        <div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">PDF Work Items (S0.1-S5.7)</div>
        <div class="kpi-val">${stats.wiDone} / ${stats.wiTotal}</div>
        <div class="kpi-sub">All 51 PDF table items tracked</div>
        <div class="progress-track"><div class="progress-fill" style="width:${Math.round((stats.wiDone / Math.max(1, stats.wiTotal)) * 100)}%"></div></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Gaps Closed (G-01..G-21)</div>
        <div class="kpi-val">${stats.gapsClosed} / ${stats.gapsTotal}</div>
        <div class="kpi-sub">Auto-computed from closing prompts</div>
        <div class="progress-track"><div class="progress-fill" style="width:${Math.round((stats.gapsClosed / Math.max(1, stats.gapsTotal)) * 100)}%"></div></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Stage Exit Gates</div>
        <div class="kpi-val">${stats.passedGates} / ${stats.totalStages}</div>
        <div class="kpi-sub">Do not enter Stage N+1 with open gate</div>
        <div class="progress-track"><div class="progress-fill" style="width:${Math.round((stats.passedGates / Math.max(1, stats.totalStages)) * 100)}%"></div></div>
      </div>
    `;

    if (stats.nextPrompt) {
      const np = stats.nextPrompt;
      const st = state.stages.find((s) => s.stage_id === np.stage);
      const startCmd = `backend\\venv\\Scripts\\python.exe phase2_tracker\\update_status.py start ${np.id}`;
      const resumeMsg = "Continue Phase 2 implementation. Check phase2_tracker/STATUS.md and run update_status.py next first to see what is completed, then execute the next prompt in PHASE2_FIX_AND_BUILD_PLAN_README.md, test it, mark it done, and commit cleanly.";
      els.heroNext.innerHTML = `
        <div>
          <div class="hero-eyebrow">${np.status === "in_progress" ? "Currently In Progress — Resume Here" : "Next Up Automatically For Agent"}</div>
          <div class="hero-title">Prompt ${esc(np.id)}: ${esc(np.title)}</div>
          <div class="hero-meta">
            <span><strong>Last Done:</strong> ${stats.lastDone ? "Prompt " + esc(stats.lastDone.id) : "None yet"}</span>
            <span>· <strong>Stage ${st.stage_id}:</strong> ${esc(st.name)} (${esc(st.weeks)})</span>
            <span>· <strong>Work Items:</strong> ${esc((np.work_items || []).join(", "))}</span>
            <span>· <strong>Gaps:</strong> ${esc((np.gaps || []).join(", "))}</span>
          </div>
        </div>
        <div class="hero-actions">
          <button class="primary" id="heroCopyAgent">Copy "Continue" Agent Instruction</button>
          <button id="heroCopyStart">Copy CLI: start ${esc(np.id)}</button>
        </div>
      `;
      document.getElementById("heroCopyAgent").onclick = () => copyText(resumeMsg, "Auto-resume agent instruction");
      document.getElementById("heroCopyStart").onclick = () => copyText(startCmd, "CLI start command");
    } else {
      els.heroNext.innerHTML = `<div><div class="hero-eyebrow">Complete</div><div class="hero-title">All 26 Prompts Completed</div><div class="hero-meta">Verify every Stage 5 Exit Gate criterion before commercial launch.</div></div>`;
    }

    const tabsHtml = [
      `<button class="stage-tab ${activeStage === "all" ? "active" : ""}" data-stage="all">
        <div class="stage-tab-top"><span>All Stages</span><span>${stats.doneCount}/${stats.totalPrompts}</span></div>
        <div class="stage-tab-sub">Weeks 1-22 Full Plan</div>
      </button>`,
      ...(state.stages || []).map((st) => {
        const sp = state.prompts.filter((p) => p.stage === st.stage_id);
        const sd = sp.filter((p) => p.status === "done").length;
        const gateOk = (st.exit_gate_criteria || []).every((c) => c.passed);
        return `
          <button class="stage-tab ${activeStage === String(st.stage_id) ? "active" : ""}" data-stage="${st.stage_id}">
            <div class="stage-tab-top">
              <span>Stage ${st.stage_id}</span>
              <span class="pill ${gateOk ? "gate-passed" : "gate-open"}">${gateOk ? "PASSED" : sd + "/" + sp.length}</span>
            </div>
            <div class="stage-tab-sub">${esc(st.name)} (${esc(st.weeks)})</div>
          </button>
        `;
      }),
    ].join("");
    els.stageTabs.innerHTML = tabsHtml;
    els.stageTabs.querySelectorAll(".stage-tab").forEach((btn) => {
      btn.onclick = () => {
        activeStage = btn.getAttribute("data-stage");
        render();
      };
    });

    const q = (els.searchInput.value || "").trim().toLowerCase();
    const stFilter = els.statusFilter.value;
    const tierFilter = els.tierFilter.value;
    const extFilter = els.extFilter.value;

    if (activeView === "gaps") {
      renderGapsView(stats.gapRows, q);
    } else if (activeView === "history") {
      renderHistoryView();
    } else {
      renderRoadmapView(stats, q, stFilter, tierFilter, extFilter);
    }
  }

  function renderRoadmapView(stats, q, stFilter, tierFilter, extFilter) {
    const stages = (state.stages || []).filter((s) => activeStage === "all" || String(s.stage_id) === activeStage);
    const nextId = stats.nextPrompt ? stats.nextPrompt.id : null;

    const htmlParts = stages.map((st) => {
      const stagePrompts = (state.prompts || []).filter((p) => {
        if (p.stage !== st.stage_id) return false;
        if (stFilter !== "all" && p.status !== stFilter) return false;
        if (tierFilter !== "all" && p.cut_tier !== tierFilter) return false;
        if (extFilter === "code_only" && p.requires_external) return false;
        if (extFilter === "external" && !p.requires_external) return false;
        if (q) {
          const hay = [p.id, p.title, ...(p.work_items || []), ...(p.gaps || []), p.notes || ""].join(" ").toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });
      if (!stagePrompts.length && (q || stFilter !== "all" || tierFilter !== "all" || extFilter !== "all")) {
        return "";
      }

      const crit = st.exit_gate_criteria || [];
      const critPassed = crit.filter((c) => c.passed).length;
      const gateOk = crit.length && critPassed === crit.length;

      const gateItemsHtml = crit.map((c) => `
        <li class="gate-item ${c.passed ? "passed" : ""}">
          <input type="checkbox" data-gate-stage="${st.stage_id}" data-gate-id="${esc(c.id)}" ${c.passed ? "checked" : ""} />
          <div>
            <strong><code>${esc(c.id)}</code></strong> ${esc(c.text)}
            ${c.evidence ? `<div style="font-size:11px;color:#86efac;">Evidence: ${esc(c.evidence)}</div>` : ""}
          </div>
        </li>
      `).join("");

      const promptsHtml = stagePrompts.map((p) => {
        const isNext = p.id === nextId;
        const doneCmd = `backend\\venv\\Scripts\\python.exe phase2_tracker\\update_status.py done ${p.id} --tests "pytest & npm build passed" --note "Completed prompt ${p.id}"`;
        return `
          <div class="prompt-card ${isNext ? "is-next" : ""} status-${esc(p.status)}">
            <div class="prompt-top">
              <div class="prompt-title-row">
                <span class="prompt-id">Prompt ${esc(p.id)}</span>
                <span class="prompt-title">${esc(p.title)}</span>
                ${isNext ? `<span class="pill" style="background:var(--accent-soft);color:var(--accent);border-color:var(--accent);">NEXT</span>` : ""}
              </div>
              <div style="display:flex;gap:8px;align-items:center;">
                <span class="pill ${esc(p.status)}">${esc(p.status.replace("_", " ").toUpperCase())}</span>
                <select class="status-select" data-prompt-status="${esc(p.id)}" aria-label="Change status for Prompt ${esc(p.id)}">
                  <option value="pending" ${p.status === "pending" ? "selected" : ""}>Pending</option>
                  <option value="in_progress" ${p.status === "in_progress" ? "selected" : ""}>In Progress</option>
                  <option value="done" ${p.status === "done" ? "selected" : ""}>Done</option>
                  <option value="blocked" ${p.status === "blocked" ? "selected" : ""}>Blocked</option>
                  <option value="deferred" ${p.status === "deferred" ? "selected" : ""}>Deferred</option>
                </select>
              </div>
            </div>
            <div class="prompt-badges">
              ${(p.work_items || []).map((w) => `<span class="pill code">${esc(w)}</span>`).join("")}
              ${(p.gaps || []).map((g) => `<span class="pill p2">${esc(g)}</span>`).join("")}
              <span class="pill ${p.cut_tier === "never_cut" ? "p0" : p.cut_tier === "core" ? "in_progress" : "p1"}">${esc(p.cut_tier.replace("_", " "))}</span>
              ${p.requires_external ? `<span class="pill deferred">External / Partner Dep</span>` : ""}
            </div>
            <div class="prompt-details">
              <div><strong>README Anchor:</strong> <code>${esc(p.readme_heading)}</code></div>
              ${p.external_note ? `<div><strong>External Dependency:</strong> ${esc(p.external_note)}</div>` : ""}
              ${p.commit_sha || p.tests_passed ? `<div><strong>Commit:</strong> <code>${esc(p.commit_sha || "-")}</code> · <strong>Verified Tests:</strong> ${esc(p.tests_passed || "-")}</div>` : ""}
              ${p.notes ? `<div><strong>Handoff Notes:</strong> ${esc(p.notes)}</div>` : ""}
              <div class="cmd-box">
                <span>${esc(doneCmd)}</span>
                <button data-copy-cmd="${esc(doneCmd)}" style="padding:3px 8px;font-size:11px;">Copy done CLI</button>
              </div>
            </div>
          </div>
        `;
      }).join("");

      return `
        <section class="stage-section">
          <div class="stage-head">
            <div>
              <h2>Stage ${st.stage_id}: ${esc(st.name)} <span style="color:var(--text-muted);font-weight:500;">(${esc(st.weeks)})</span></h2>
              <div class="stage-desc">${esc(st.outcome)} · Branch: <code>${esc(st.branch)}</code></div>
            </div>
            <span class="pill ${gateOk ? "gate-passed" : "gate-open"}">Exit Gate: ${gateOk ? "PASSED" : "OPEN"} (${critPassed}/${crit.length})</span>
          </div>
          <details class="gate-box" ${activeStage !== "all" || st.stage_id === state.current_stage ? "open" : ""}>
            <summary>Stage ${st.stage_id} Exit Gate Criteria (${critPassed}/${crit.length} passed)</summary>
            <ul class="gate-list">${gateItemsHtml}</ul>
          </details>
          <div class="prompt-list">${promptsHtml}</div>
        </section>
      `;
    }).join("");

    els.mainContent.innerHTML = htmlParts || `<div class="kpi-card">No prompts match the current filters.</div>`;

    els.mainContent.querySelectorAll("[data-copy-cmd]").forEach((btn) => {
      btn.onclick = () => copyText(btn.getAttribute("data-copy-cmd"), "CLI command");
    });

    els.mainContent.querySelectorAll("[data-prompt-status]").forEach((sel) => {
      sel.onchange = () => {
        const pid = sel.getAttribute("data-prompt-status");
        const val = sel.value;
        const p = state.prompts.find((x) => x.id === pid);
        if (!p) return;
        p.status = val;
        if (val === "done") {
          p.completed_at = new Date().toISOString();
          markPreviewDirty(`backend\\venv\\Scripts\\python.exe phase2_tracker\\update_status.py done ${pid} --tests "verified"`);
        } else if (val === "in_progress") {
          p.started_at = new Date().toISOString();
          markPreviewDirty(`backend\\venv\\Scripts\\python.exe phase2_tracker\\update_status.py start ${pid}`);
        } else if (val === "blocked") {
          markPreviewDirty(`backend\\venv\\Scripts\\python.exe phase2_tracker\\update_status.py block ${pid} --note "blocked"`);
        } else if (val === "deferred") {
          markPreviewDirty(`backend\\venv\\Scripts\\python.exe phase2_tracker\\update_status.py defer ${pid} --note "deferred per Section 7.2"`);
        } else {
          markPreviewDirty(`backend\\venv\\Scripts\\python.exe phase2_tracker\\update_status.py reset ${pid}`);
        }
        render();
      };
    });

    els.mainContent.querySelectorAll("[data-gate-stage]").forEach((chk) => {
      chk.onchange = () => {
        const sid = Number(chk.getAttribute("data-gate-stage"));
        const cid = chk.getAttribute("data-gate-id");
        const st = state.stages.find((x) => x.stage_id === sid);
        if (!st) return;
        const crit = st.exit_gate_criteria.find((c) => c.id === cid);
        if (!crit) return;
        crit.passed = chk.checked;
        markPreviewDirty(`backend\\venv\\Scripts\\python.exe phase2_tracker\\update_status.py gate ${sid} ${cid} --passed ${chk.checked ? "true" : "false"}`);
        render();
      };
    });
  }

  function renderGapsView(gapRows, q) {
    const filtered = gapRows.filter((g) => {
      if (activeStage !== "all" && !(g.target_stages || []).includes(Number(activeStage))) return false;
      if (q) {
        const hay = [g.id, g.priority, g.summary, ...(g.closing_prompts || [])].join(" ").toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
    const rowsHtml = filtered.map((g) => {
      const badgeCls = g.computed_status === "CLOSED" ? "done" : g.computed_status === "IN_PROGRESS" ? "in_progress" : "pending";
      return `
        <tr>
          <td><code>${esc(g.id)}</code></td>
          <td><span class="pill ${esc(g.priority.toLowerCase())}">${esc(g.priority)}</span></td>
          <td><span class="pill ${badgeCls}">${esc(g.computed_status)}</span></td>
          <td>${esc((g.target_stages || []).map((s) => "Stage " + s).join(", "))}</td>
          <td>${(g.closing_prompts || []).map((p) => `<span class="pill code">Prompt ${esc(p)}</span>`).join(" ")}</td>
          <td>${esc(g.summary)}</td>
        </tr>
      `;
    }).join("");
    els.mainContent.innerHTML = `
      <table>
        <thead><tr><th>Gap</th><th>Pri</th><th>Live Status</th><th>Stages</th><th>Closing Prompts</th><th>Description</th></tr></thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    `;
  }

  function renderHistoryView() {
    const hist = (state.history || []).slice().reverse();
    if (!hist.length) {
      els.mainContent.innerHTML = `<div class="kpi-card">No execution history recorded yet. When an agent runs <code>update_status.py start 0.1</code> or <code>done 0.1</code>, transitions appear here chronologically.</div>`;
      return;
    }
    const rows = hist.map((h) => `
      <tr>
        <td><code>${esc(h.timestamp)}</code></td>
        <td><strong>${esc(h.event)}</strong></td>
        <td><code>${esc(h.target_id)}</code></td>
        <td>${esc(h.actor)}</td>
        <td>${esc(h.detail)}</td>
      </tr>
    `).join("");
    els.mainContent.innerHTML = `
      <table>
        <thead><tr><th>Timestamp (UTC)</th><th>Event</th><th>Target</th><th>Actor</th><th>Details</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    `;
  }

  document.querySelectorAll(".view-btn").forEach((btn) => {
    btn.onclick = () => {
      document.querySelectorAll(".view-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeView = btn.getAttribute("data-view");
      render();
    };
  });

  [els.searchInput, els.statusFilter, els.tierFilter, els.extFilter].forEach((el) => {
    el.addEventListener("input", render);
    el.addEventListener("change", render);
  });

  document.getElementById("btnCopyResume").onclick = () => {
    const msg = "Continue Phase 2 implementation. Inspect phase2_tracker/STATUS.md and run `update_status.py next` first to see what is covered and executed, then implement the exact next prompt in PHASE2_FIX_AND_BUILD_PLAN_README.md, verify tests, mark it done via update_status.py done, and commit cleanly.";
    copyText(msg, "Auto-resume agent instruction");
  };
  document.getElementById("btnDownloadJson").onclick = downloadStatusJson;
  document.getElementById("btnDownloadJsonBanner").onclick = downloadStatusJson;
  document.getElementById("btnCopyCliBatch").onclick = () => {
    if (!pendingCliCommands.length) return showToast("No preview CLI changes");
    copyText(pendingCliCommands.join("\n"), "Queued CLI commands");
  };
  els.btnResetPreview.onclick = () => {
    state = JSON.parse(JSON.stringify(SAVED_STATE));
    pendingCliCommands = [];
    els.previewBanner.classList.remove("visible");
    els.btnResetPreview.style.display = "none";
    render();
    showToast("Reset to saved status.json");
  };

  render();
})();
</script>
</body>
</html>
"""


def generate_dashboard_html(state: Dict[str, Any]) -> str:
    payload = json.dumps(state, ensure_ascii=False).replace("</", "<\\/")
    return DASHBOARD_HTML_TEMPLATE.replace("__STATE_JSON__", payload)


def sync_outputs(state: Dict[str, Any], state_path: Path) -> Tuple[Path, Path]:
    recompute_derived_fields(state)
    out_dir = state_path.parent
    md_path = out_dir / "STATUS.md"
    html_path = out_dir / "dashboard.html"
    md_path.write_text(generate_status_markdown(state), encoding="utf-8")
    html_path.write_text(generate_dashboard_html(state), encoding="utf-8")
    return md_path, html_path


def cmd_next(state: Dict[str, Any]) -> None:
    metrics = compute_metrics(state)
    last_done, target, prior_open_gates = resolve_next_pointer(state)
    commits = recent_git_log(5)

    print("=== ClaimSathi AI Phase 2 — Agent Resume Briefing ===")
    print(
        f"Progress: {metrics['done_prompts']}/{metrics['total_prompts']} prompts | "
        f"{metrics['done_work_items']}/{metrics['total_work_items']} work items | "
        f"{metrics['closed_gaps']}/{metrics['total_gaps']} gaps closed | "
        f"{metrics['passed_gates']}/{metrics['total_stages']} stage gates passed"
    )
    if last_done:
        print(
            f"Last Completed: Prompt {last_done['id']} ({last_done['title']}) "
            f"@ {last_done.get('completed_at')} | commit={last_done.get('commit_sha') or 'pending'}"
        )
        if last_done.get("tests_passed"):
            print(f"  Tests Verified: {last_done['tests_passed']}")
        if last_done.get("notes"):
            print(f"  Notes: {last_done['notes']}")
    else:
        print("Last Completed: None yet (baseline ready).")

    if prior_open_gates:
        print("\n[WARNING] Prior stage(s) still have OPEN exit-gate criteria:")
        for g in prior_open_gates:
            st = g["stage"]
            print(f"  - Stage {st['stage_id']} ({st['name']}):")
            for c in g["open_criteria"]:
                print(f"      [ ] {c['id']}: {c['text']}")

    print("")
    if target:
        mode = "RESUME IN-PROGRESS" if target["status"] == "in_progress" else "NEXT PENDING"
        st = find_stage(state, target["stage"])
        print(f"Action ({mode}): Prompt {target['id']} — {target['title']}")
        print(f"  Stage: Stage {st['stage_id']} ({st['name']}, {st['weeks']}) | Branch: {st['branch']}")
        print(f"  Work Items: {', '.join(target['work_items'])} | Gaps: {', '.join(target['gaps'])}")
        print(f"  README Section: {target['readme_heading']}")
        print(f"  Suggested Commit: {target['suggested_commit']}")
        if target.get("requires_external") and target.get("external_note"):
            print(f"  External Dependency Note: {target['external_note']}")
        if target["status"] == "pending":
            print(f"  Start Command: python phase2_tracker/update_status.py start {target['id']}")
    else:
        print("Action: All 26 prompts are complete! Verify Stage 5 Exit Gate in PHASE2_FIX_AND_BUILD_PLAN_README.md.")

    if commits:
        print("\nRecent Git Commits:")
        for c in commits:
            print(f"  {c}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ClaimSathi AI Phase 2 Status Tracker & Dashboard CLI")
    parser.add_argument(
        "--state-file",
        default=str(DEFAULT_STATE_FILE),
        help="Path to status.json (defaults to phase2_tracker/status.json)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("next", help="Inspect completed work, open gates, and exact next prompt")
    sub.add_parser("sync", help="Regenerate STATUS.md and dashboard.html from status.json")

    p_start = sub.add_parser("start", help="Mark a prompt as in_progress")
    p_start.add_argument("prompt_id")
    p_start.add_argument("--note", default="")
    p_start.add_argument("--actor", default="agent")

    p_done = sub.add_parser("done", help="Mark a prompt as done and sync STATUS.md + dashboard.html")
    p_done.add_argument("prompt_id")
    p_done.add_argument("--tests", required=True, help="Concise summary of verified tests/build")
    p_done.add_argument("--commit", default=None, help="Git commit SHA (or omit to mark pending-commit)")
    p_done.add_argument("--note", default="")
    p_done.add_argument("--actor", default="agent")

    p_rc = sub.add_parser("record-commit", help="Attach Git commit SHA after committing a completed prompt")
    p_rc.add_argument("prompt_id")
    p_rc.add_argument("sha", nargs="?", default=None)
    p_rc.add_argument("--actor", default="agent")

    p_blk = sub.add_parser("block", help="Mark a prompt as blocked")
    p_blk.add_argument("prompt_id")
    p_blk.add_argument("--note", required=True)
    p_blk.add_argument("--actor", default="agent")

    p_def = sub.add_parser("defer", help="Mark a prompt as deferred (per Section 7.2 Cut Order)")
    p_def.add_argument("prompt_id")
    p_def.add_argument("--note", required=True)
    p_def.add_argument("--actor", default="agent")

    p_rst = sub.add_parser("reset", help="Reset a prompt back to pending")
    p_rst.add_argument("prompt_id")
    p_rst.add_argument("--actor", default="agent")

    p_gate = sub.add_parser("gate", help="Update a Stage Exit Gate criterion")
    p_gate.add_argument("stage_id", type=int)
    p_gate.add_argument("criterion_id")
    p_gate.add_argument("--passed", required=True, choices=["true", "false"])
    p_gate.add_argument("--evidence", default="")
    p_gate.add_argument("--actor", default="agent")

    args = parser.parse_args(argv)
    state_path = Path(args.state_file).resolve()
    state = load_state(state_path)

    if args.command == "next":
        cmd_next(state)
        return 0

    if args.command == "sync":
        save_state(state, state_path)
        md_path, html_path = sync_outputs(state, state_path)
        print(f"Synced: {md_path} and {html_path}")
        return 0

    if args.command == "start":
        p = find_prompt(state, args.prompt_id)
        p["status"] = "in_progress"
        if not p.get("started_at"):
            p["started_at"] = utc_now_iso()
        if args.note:
            p["notes"] = args.note
        append_history(state, "PROMPT_STARTED", p["id"], args.actor, f"Started {p['title']}")
    elif args.command == "done":
        p = find_prompt(state, args.prompt_id)
        p["status"] = "done"
        if not p.get("started_at"):
            p["started_at"] = utc_now_iso()
        p["completed_at"] = utc_now_iso()
        p["tests_passed"] = args.tests
        p["commit_sha"] = args.commit or p.get("commit_sha") or "pending-commit"
        if args.note:
            p["notes"] = args.note
        append_history(
            state,
            "PROMPT_COMPLETED",
            p["id"],
            args.actor,
            f"Tests: {args.tests} | Commit: {p['commit_sha']}",
        )
    elif args.command == "record-commit":
        p = find_prompt(state, args.prompt_id)
        sha = args.sha or current_git_head_short()
        p["commit_sha"] = sha
        append_history(state, "COMMIT_RECORDED", p["id"], args.actor, f"Recorded commit {sha}")
    elif args.command == "block":
        p = find_prompt(state, args.prompt_id)
        p["status"] = "blocked"
        p["notes"] = args.note
        append_history(state, "PROMPT_BLOCKED", p["id"], args.actor, args.note)
    elif args.command == "defer":
        p = find_prompt(state, args.prompt_id)
        p["status"] = "deferred"
        p["notes"] = args.note
        append_history(state, "PROMPT_DEFERRED", p["id"], args.actor, args.note)
    elif args.command == "reset":
        p = find_prompt(state, args.prompt_id)
        p["status"] = "pending"
        p["started_at"] = None
        p["completed_at"] = None
        p["tests_passed"] = None
        p["commit_sha"] = None
        p["notes"] = ""
        append_history(state, "PROMPT_RESET", p["id"], args.actor, "Reset to pending")
    elif args.command == "gate":
        st = find_stage(state, args.stage_id)
        crit = next((c for c in st.get("exit_gate_criteria", []) if c["id"] == args.criterion_id), None)
        if not crit:
            raise ValueError(f"Unknown criterion '{args.criterion_id}' in Stage {args.stage_id}")
        passed = args.passed == "true"
        crit["passed"] = passed
        crit["verified_at"] = utc_now_iso() if passed else None
        if args.evidence:
            crit["evidence"] = args.evidence
        append_history(
            state,
            "GATE_UPDATED",
            f"Stage {args.stage_id}/{args.criterion_id}",
            args.actor,
            f"passed={passed} ({args.evidence or 'no note'})",
        )

    save_state(state, state_path)
    md_path, html_path = sync_outputs(state, state_path)
    print(f"Updated {state_path.name}, regenerated {md_path.name} and {html_path.name}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
