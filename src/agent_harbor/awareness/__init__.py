"""Awareness: memory, standing instructions, settings, the data map, attention, calendar
understanding and trackers (the design notes; task 0077 P1 foundation).

A shared module (handoff 2026-10-28 section 4): every capability belongs to the tool catalog, not
to an agent; every function takes `person` and `scope` explicitly. The coordinator side here is
plain code (CLAUDE.md Rule 1: no process, no model); model steps run in the worker.

Modules and their owners (each package fills only its module; contracts in the design notes
"0077 P1 foundation"):
    models.py            P1    model_for(role, settings, env): the model policy (design 8A)
    switches.py          P1    kill switches (~/agent-harbor/config/awareness.json)
    settings.py          A4a   effective(c, person, scope, key); settings_registry.py the keys
    access.py            A4b   lease settings snapshot + enforcement view (design 7.4)
    attention.py         A7    submit(c, Signal) (P1), decision and delivery (A7)
    summaries.py         A7    today / week summaries schedule
    memory.py            A1    memory store; add_fact for other packages
    learn.py             A6    learning and nightly consolidation
    instructions.py      A3    standing instructions
    brief.py             A2    the awareness brief (preview kind `brief`)
    data_map.py          A2b   map of lists and calendars
    list_routing.py      A2c   reminder_add routing
    calendar.py          A8    calendar watcher, reminders observer, calendar understanding
    trackers.py          A9    trackers
    preview.py           P1    `agent-harbor awareness preview` registry and plumbing
    hooks.py             P1    Coordinator.maintenance hook points
    status.py            P1    `agent-harbor awareness status`
"""
