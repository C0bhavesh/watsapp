# Observations Log

> Owner-requested memory notes. Convention: when the owner says "save this in the memory folder",
> append the NEXT NUMBERED entry here (newest at the bottom) and update `docs/FR/_pipeline_status.md`.

<!-- entries below -->

## 1. 2026-12-18 — "Why" reply after a button tap returns the error message (OPEN, needs logs)
- **Observation:** In the admin panel, the customer's "Why" text (sent after a Cancel tap) appears, but the bot's reply to it is the generic error reply. Unlike the vanished-tap bug, this one runs through the normal `run_turn` path, so it is a separate bug.
- **Status:** not investigated. The debugger needs Vercel/server logs from the timestamp of that error reply before forming any hypothesis (evidence gate).
- **Next:** owner pulls the logs, then route to `systematic-debugger` with the raw bug text only. Raise it after the Option A panel-visibility fix (branch `fix/button-tap-panel-visibility`) is reported back.
