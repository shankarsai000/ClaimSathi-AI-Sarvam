# ClaimSathi AI — Agent Execution & Phase 2 Auto-Resume Rules

These instructions apply across the entire `ClaimSathi AI` repository whenever an AI agent is asked to implement, continue, fix, or verify Phase 2 work.

---

## 1. Mandatory Before-Work Auto-Resume Check
When the user says **"continue"**, **"start working"**, **"execute"**, **"start implementation"**, **"look at the previous step"**, or **"next step"** (especially when they do NOT name a specific prompt number):

1. **Inspect Progress First (Never Guess):**
   Run the tracker resume command and inspect the status dashboard snapshot + git history:
   ```powershell
   & "d:\ClaimSathi AI\backend\venv\Scripts\python.exe" phase2_tracker/update_status.py next
   git -C "d:\ClaimSathi AI" log -n 5 --oneline
   ```
   Also read [`phase2_tracker/STATUS.md`](./phase2_tracker/STATUS.md) to verify what was covered, which prompts are `done`, whether any prompt is `in_progress`, and whether any prior stage has an open Exit Gate.
2. **Respect Resume & Stage Gate Precedence:**
   - If a prompt is `in_progress`, **resume and finish it** before starting a new one.
   - Do **NOT** cross into Stage `N+1` while a software-verifiable Exit Gate criterion of Stage `N` is still open (unless the user explicitly approves deferring an external-only dependency such as signed partner MOUs or external lawyer review).
3. **Load Exact Specification:**
   Open [`PHASE2_FIX_AND_BUILD_PLAN_README.md`](./PHASE2_FIX_AND_BUILD_PLAN_README.md) at the exact `README Section` printed by `update_status.py next`.
4. **Mark Active Before Editing Code:**
   ```powershell
   & "d:\ClaimSathi AI\backend\venv\Scripts\python.exe" phase2_tracker/update_status.py start <PROMPT_ID> --note "Starting execution"
   ```

---

## 2. Mandatory Post-Prompt Verification, Tracking & Git Hygiene
Right after completing a prompt's implementation:

1. **Run All Required Checks (Windows PowerShell 5.1 syntax: `;` and `$LASTEXITCODE`, never `&&` or `||`):**
   - Run the prompt's `"Done when"` checks.
   - Run backend `pytest` and frontend `npm run build` (`Push-Location frontend; npm run build; $ec = $LASTEXITCODE; Pop-Location`).
2. **Mark Prompt Done Immediately (Syncs `status.json`, `STATUS.md` & `dashboard.html`):**
   ```powershell
   & "d:\ClaimSathi AI\backend\venv\Scripts\python.exe" phase2_tracker/update_status.py done <PROMPT_ID> --tests "<exact pass counts>" --note "<concise handoff note>"
   ```
   If any Stage Exit Gate criterion (`G0-1`, etc.) is now satisfied, record it right away:
   ```powershell
   & "d:\ClaimSathi AI\backend\venv\Scripts\python.exe" phase2_tracker/update_status.py gate <STAGE_ID> <CRITERION_ID> --passed true --evidence "<verified proof>"
   ```
3. **Zero-Leakage Git Commit & Push:**
   - Check `git status --short` — **NEVER** commit `backend/.env`, `*.db`, `*.pt`, `*.pth`, or raw user uploads in `storage/`.
   - Stage only the prompt's scoped code/test/doc files **plus** the updated `phase2_tracker/` files (`status.json`, `STATUS.md`, `dashboard.html`), commit using the prompt's suggested conventional commit message (`[S#.#][G-##]`), update commit SHA via `record-commit <PROMPT_ID>`, and push to `origin`.

---

## 3. Hard Security & Privacy Invariants
- **NEVER** read, print, log, or copy secrets, API keys, or DB URLs from `backend/.env`.
- Keep changes additive and non-breaking unless a work item explicitly retires a path (e.g., `S2.1` SQLite removal, `S2.9` token cookie migration).
- Engineering guidance only: never mark regulatory compliance as legally "compliant" without counsel sign-off; use `"designed for"`.
