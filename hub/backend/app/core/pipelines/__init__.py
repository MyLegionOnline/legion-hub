"""Pipelines: saved task-graph templates and their runs (internal design notes).

* :mod:`.spec` — the one validator for a template ``spec`` (UI and ChatMaster).
* :mod:`.render` — ``{{…}}`` references of a node prompt → the Inputs block.
* :mod:`.runs` — run lifecycle: room queue, tasks of a run, status, timeouts.
"""
