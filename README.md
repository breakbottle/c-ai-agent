# Controller Agent

Controller Agent is a controller-governed AI harness for local models.

It combines identity, memory, capabilities, and a bounded micro-run workflow so an agent can:

- form a candidate answer
- validate that answer with allowed evidence and tools
- execute grounded actions through the controller
- work through the full active task snapshot in one invocation
- preserve task and memory history
- fail honestly when no validation path exists

Current release stage: `MVP-Alpha`

It organizes the runtime into four main domains:

- `model`
- `capabilities`
- `memory`
- `identity`

## Current Status

The current runtime can:

- build an ordered LLM payload
- call a selected local Ollama model
- expose built-in controller capabilities
- expose custom script-class capabilities
- execute capability actions through the controller
- run controller-owned workflow micro-runs for:
  - question normalization
  - candidate answer formation
  - action selection
  - answer synthesis
  - answer verification
  - JSON repair
- treat the first answer as a hypothesis that must be validated before delivery
- load init policy docs from `controller/files` so controller-internal questions have grounded local guidance
- require synthesized answers and verification to cite explicit evidence refs from the active workflow
- reject hallucinated file paths, repeated file reads, and invalid manifest methods before execution
- write compact runtime events to `controller/runtime.jsonl`
- reconcile runtime events back into live memory after a run completes
- sync `identity/current-tasks.md` from live memory so resolved tasks are removed and unresolved follow-up questions can surface as active work
- read active work from simple `- task` lines in `identity/current-tasks.md` while still accepting legacy checkbox lines
- reconcile per-task runtime results back into memory using the same simple `- task` format end-to-end
- route tasks through a tighter harness policy that classifies questions and limits which evidence sources are valid for each one
- attempt bounded local file discovery before unresolved failure
- attempt one bounded relevant MCP discovery step when the task policy allows it
- clean and dedupe unresolved follow-up task wording so repaired questions do not create duplicate queue items
- keep init controller files available as startup evidence for the full batch run
- expose non-init controller files as startup metadata with short summaries so the harness can lazy-load relevant files
- generate an MCP offerings startup index so configured server descriptions and observed tools are visible at startup
- record answer validation state as `supported`, `inferred`, or `unsupported`
- normalize repaired action payloads so `arguments: null` does not fail a valid controller action

## Running

```bash
python3 agent.py
```

This will:

1. build the runtime payload
2. snapshot the active task lines
3. for each active task:
4. normalize the task into a research question
5. form a candidate answer hypothesis and the claims that must be validated
6. attempt an answer from the currently available evidence
7. select the next best grounded controller action when more evidence is needed
8. validate that action against the enabled manifest, discovered file paths, and workflow policy
9. execute the action through the controller
10. synthesize and verify a final answer when the evidence is sufficient
11. reconcile the completed task run back into live memory and refresh task state
12. clean up the local model runtime once the full task batch ends

If there is no active task line in [current-tasks.md](/Users/cbot/dev/tools/ai%20agents/c-agent/identity/current-tasks.md), the agent now exits cleanly with an idle message instead of inventing placeholder work or writing bogus memory.

The current default local model is `qwen2.5:3b`. The harness lets the model form a hypothesis first, but the answer is only delivered when the controller can validate it with the allowed evidence sources for that task type.

The harness can now distinguish between directly supported answers and grounded inferred answers, but the inference path still needs live tuning for weaker local models.

To print the full startup payload and hidden prompt wrapper that is sent into the model layer without running the full task workflow:

```bash
python3 -c 'from agent import Agent; print(Agent().startup())'
```

## First Run

For a clean extracted copy:

1. confirm the model settings in [config.json](/Users/cbot/dev/tools/ai%20agents/c-agent/config.json)
2. if you use a local Ollama daemon, leave `model.endpoint` on `http://127.0.0.1:11434/api/generate`
3. if you use a remote or internal Ollama host, update `model.endpoint` before running the production build
4. run:

```bash
npm run build:prod
```

5. add one or more task lines to [current-tasks.md](/Users/cbot/dev/tools/ai%20agents/c-agent/identity/current-tasks.md) using:

```md
- your task here
```

6. optionally inspect the startup payload:

```bash
npm run inspect:startup
```

7. run the agent:

```bash
python3 agent.py
```

## Build

Development validation build:

```bash
npm run build:dev
```

This runs:

- unit tests
- Python compile checks for the runtime entrypoints

Production package build:

```bash
npm run build:prod
```

Run this inside the exported production copy after your external archive/deploy process has already placed the files where they belong.

This build:

1. checks required runtime dependencies
2. if the configured Ollama endpoint is local, starts Ollama if it is installed but not already running
3. if the configured Ollama endpoint is local, verifies the configured model exists and attempts to pull it if missing
4. runs the Python compile check
5. runs the reset script so mutable runtime files are ready for production use

Current production preflight checks:

- `python3`
- `npm`
- configured model provider and endpoint from [config.json](/Users/cbot/dev/tools/ai%20agents/c-agent/config.json)
- local `ollama` availability only when the configured endpoint is `localhost` or `127.0.0.1`

If the machine is missing `python3` or `npm`, the build fails fast with a clear message. If the configured Ollama endpoint is local, the build also requires `ollama` and tries to pull the selected model when it is missing. If the configured Ollama endpoint is remote, the build skips local service-management checks and assumes that endpoint is managed elsewhere.

## Production Export

Production archives are controlled by [.gitattributes](/Users/cbot/dev/tools/ai%20agents/c-agent/.gitattributes).

Before every commit, review and update [.gitattributes](/Users/cbot/dev/tools/ai%20agents/c-agent/.gitattributes) so the production export list stays accurate as files are added, removed, or repurposed.

The export keeps only the files required to boot and run an active agent:

- runtime code
- runtime configs
- runtime identity markdown
- runtime controller grounding files
- mutable state files with factory-default contents

The export intentionally leaves out tests, roadmap/changelog architecture docs, build helpers, and sample/example files.

To reset mutable runtime state manually:

```bash
npm run reset
```

The reset step:

- blanks `controller/runtime.jsonl`
- blanks `memory/memory.jsonl`
- blanks `memory/extended_memory.jsonl`
- blanks `identity/current-tasks.md`
- removes cached Python bytecode
- clears archived memory payloads while preserving `memory/archive/.gitkeep`

## Runtime Logs

Runtime events are written to:

- `controller/runtime.jsonl`

This file is intentionally ignored by git and recreated by the reset script when needed.

## Tests

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
```

## Known Limits

- general-world knowledge questions remain unresolved unless the harness can validate them through startup evidence, local controller files, or another allowed capability
- MCP support is still partial:
  - streamable HTTP and stdio tool listing work
  - SSE is incomplete
  - grounded MCP tool execution beyond listing is still future work
- MCP tool listing can now be guided by the generated offerings index and per-batch tool cache, but grounded MCP tool execution beyond listing is still future work
- answer synthesis and verification still need tuning for shallower local models
