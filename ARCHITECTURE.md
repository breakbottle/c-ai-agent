# Architecture

## Overview

C-Agent is a controller-governed local AI runtime.

The runtime is built from four domains:

- `identity`
- `memory`
- `controller`
- `model`

The design goal is simple: let a local model do useful work inside a constrained harness, with evidence, memory, and honest failure behavior.

## Main Components

### Identity

Identity files define:

- who the agent is
- what role it should play
- how each micro-run should behave
- how final responses should be framed

Key files live in [`identity/`](./identity).

### Memory

Memory is stored in JSONL files and supports:

- live unresolved and resolved records
- task follow-up state
- attempt history
- reconciliation from runtime logs

Key files live in [`memory/`](./memory).

### Controller

The controller is the governed action layer.

It is responsible for:

- exposing approved capabilities
- validating controller actions
- reading controller file packs
- managing MCP discovery surfaces
- reconciling runtime outcomes back into memory

Key files live in [`controller/`](./controller).

### Model

The model is treated as a bounded worker, not an all-powerful orchestrator.

The harness uses multiple micro-runs to keep the model focused on one job at a time.

## Workflow

For each active task, the runtime follows a bounded loop:

1. load startup context
2. normalize the task into a solvable question shape
3. produce a candidate answer and claims to validate
4. attempt synthesis from current evidence
5. if more evidence is needed, choose a grounded controller action
6. validate the proposed action against policy and manifest
7. execute the action if allowed
8. synthesize again with the new evidence
9. verify the answer as `supported`, `inferred`, or `unsupported`
10. reconcile the task outcome into memory

## Evidence Model

The runtime prefers this order:

1. startup identity and init files
2. memory context
3. lazy-loaded controller files
4. bounded MCP discovery when allowed
5. grounded inference

If the evidence is not good enough, the task should remain unresolved.

## Why Multiple Micro-Runs

The micro-run design exists so smaller local models can still contribute useful work.

Current bounded workflow steps include:

- question normalizer
- candidate answer
- action selector
- answer synthesizer
- answer verifier
- JSON repair

Not every task uses every step, but the harness keeps them available because different failure modes need different recovery paths.

## Current Limits

The main known gaps today are:

- deliverable-shape enforcement is still too loose in some strategy tasks
- broad briefs still need decomposition
- MCP execution is less mature than MCP discovery
- repeated-state escalation and richer unresolved research agendas are still future work

## Design Principle

C-Agent is intentionally conservative.

It is better to:

- show grounded reasoning
- surface validation gaps
- keep unresolved work alive

than to produce a polished but unsupported answer.
