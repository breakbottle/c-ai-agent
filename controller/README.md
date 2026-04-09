# Controller Tool Authoring

This folder contains the base controller plus the capability manifest and tool extension surface.

## Custom Tool Authoring Rule

New custom scripts and tools should include a structured comment block that the controller can read when generating a capability manifest entry.

Preferred block format:

```python
"""
author: your-name
orchestrator: your-name
name: file_rag
description: Retrieve grounded file context from the controller files root.
class: FileRag
method: retrieve_files
params:
  - query: string, required, what to search for
  - limit: integer, optional, max number of results
returns: array, matched file results with relevant content
how_to_use: Use this when you need approved file context for grounding.
"""
```

Supported fields:

- `author`
- `orchestrator`
- `name`
- `description`
- `class`
- `method`
- `params`
- `returns`
- `how_to_use`

## Manifest Generation Behavior

The controller method `build_capability_manifest_entry(script_path)` should:

1. look for structured comment metadata first
2. use that metadata to build a stronger capability manifest entry
3. fall back to AST/signature inspection if the metadata block is missing
4. include a warning in the generated output so the user knows the entry should be reviewed before shipping

Current manual usage:

```bash
python3 controller/build_capability.py ./controller/agent_entry.py
```

## Shipping Guidance

- prefer explicit metadata blocks for custom tools
- generated manifest entries are scaffolds, not final truth
- review generated descriptions, params, and return shapes before enabling a capability

## Controller Memory Methods

The base controller exposes live-memory write methods for the agent.

These methods only operate on `memory/memory.jsonl`.

They do not write to:

- `extended_memory.jsonl`
- `archive/`

Available methods:

- `add_mem(payload)`
- `update_mem(key, payload=None, follow_up_attempt=None)`

### `add_mem(payload)`

Use this when the agent starts a new task attempt and needs to create a live standard memory record.

Expected payload shape:

- `request`: non-empty string
- `outcome`: string or `null`
- `resolved`: boolean
- `resolution_reason`: string or `null`
- `mood`: string or `null`
- `summary`: non-empty string
- `follow_up`: required only when `resolved` is `false`

Controller behavior:

- fills `key` when omitted
- fills `timestamp` when omitted
- forces `record_type` to `standard`
- forces `reference` to `null`
- forces `archived` to `false`
- forces `archive` to `null`

### `update_mem(key, payload=None, follow_up_attempt=None)`

Use this when the agent needs to update an existing live standard memory record during the current run.

Typical uses:

- mark a record resolved
- improve the summary or outcome
- add or replace a `follow_up` question
- append a new `follow_up_attempt`

`follow_up_attempt` shape:

- `action`: non-empty string
- `result`: non-empty string
- `notes`: non-empty string
- `timestamp`: optional; controller fills it when omitted

Important rules:

- only live `standard` records can be updated through the controller
- unresolved records must keep `follow_up.question`
- `follow_up.question` must be written as a question
- `follow_up_attempt` can only be appended when a `follow_up` object already exists

## Runtime Reconciliation

The controller cleanup flow also includes a runtime-to-memory reconciliation step.

Purpose:

- let the main run focus on task execution
- keep `controller/runtime.jsonl` as the source of truth for what actually happened
- create or skip a live memory write after the run based on the most recent runtime events

Implementation:

- `controller/runtime_reconcile.py`
- `RuntimeReconciler.reconcile_run(run_id, runtime_context)`

Behavior:

- reads the most recent runtime events for the finished run
- skips reconciliation when a successful `memory_manager` action already happened during the run
- otherwise creates a new live `standard` memory record in `memory/memory.jsonl`
- logs a `runtime_reconcile` event back to `controller/runtime.jsonl`

This keeps runtime logging and memory persistence separate while still ensuring a run is not lost when the model fails to persist memory directly.
