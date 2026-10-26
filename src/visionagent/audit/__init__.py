"""Autonomous app audit: explore an app without a goal, map every screen and
transition with evidence, and judge it -- deterministic design-rule checks,
conventions learned from the app itself, vision-model review of screens and
animations, plus performance and crash signals from the same run.

Module map (each layer only uses the ones above it):

  models.py      -- data model; audit.json is a dump of AuditReport
  evidence.py    -- EvidenceStore: where screenshots/frame bursts/annotations go
  appmap.py      -- screen fingerprints, element keys, AppMapBuilder (+ repro paths)
  transition.py  -- act, then capture a frame burst until the screen settles
  checks.py      -- deterministic rule checks on (UiTree, screenshot)
  learn.py       -- infer conventions from the app, flag outliers
  annotate.py    -- draw problem boxes onto screenshots
  navigator.py   -- optional LLM help for forms / getting unstuck
  explorer.py    -- the crawl loop (fast, no model in the common path)
  grouping.py    -- collapse findings with one root cause (occurrences + locations)
  verify.py      -- adversarial second-look model call for model/animation findings
  impact.py      -- impact score + reason, one-level severity nudge, ranking
  judge.py      -- turns evidence into AuditFindings, concurrently with exploring
  orchestrator.py-- runs the whole audit across a condition matrix

Platform-agnostic: depends on core.device.DeviceDriver and
core.diagnostics.DeviceDiagnostics only, never on drivers/*.
"""
