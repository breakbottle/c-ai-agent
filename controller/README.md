# Controller

The controller is the governed tool and reconciliation layer for C-Agent.

## Responsibilities

The controller is responsible for:

- loading capability manifest entries
- validating requested actions before execution
- exposing controller-owned file access
- reading configured MCP server definitions
- writing compact runtime events
- reconciling runtime outcomes back into memory

## Files

- `controller.py`: main controller implementation
- `agent-entry.json`: enabled capability manifest
- `controller-config.json`: controller runtime settings
- `mcp-config.json`: configured MCP servers
- `runtime_reconcile.py`: runtime-to-memory reconciliation logic
- `files/`: local grounding documents and startup guidance
- `security/`: controller security configuration

## File Packs

Files in `controller/files/` are part of the grounded evidence surface.

Typical usage pattern:

- `init.*` files are loaded into startup context
- non-init files are exposed as discoverable file metadata
- relevant non-init files can be lazy-loaded during a run

## Runtime Reconciliation

The controller writes runtime events to `controller/runtime.jsonl` and reconciles those events into `memory/memory.jsonl` after each task run.

This separation helps the runtime preserve what actually happened, even when the model fails to persist memory directly.

## MCP

Configured MCP servers are defined in `mcp-config.json`.

The current runtime is stronger at:

- MCP server discovery
- tool-list inspection

than at deep grounded MCP tool execution.
