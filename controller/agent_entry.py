"""
author: codex
orchestrator: Clint Cain
name: agent_entry
description: Controller-side custom runtime entry for this agent implementation.
method: start
params:
  - runtime_context: object, required, aggregated runtime payload returned by the base controller
  - prompt_instructions: object, required, hidden model-facing instructions loaded from identity files
returns: string, formatted startup output for the current agent behavior
how_to_use: Use this as the custom runtime layer after controller init has assembled identity, memory, and capability context.
"""

import json
from typing import Any

def start(runtime_context: dict[str, Any], prompt_instructions: dict[str, str | None]) -> str:
    """Build the prompt that will be sent to the selected model."""
    ordered_payload: dict[str, Any] = {}

    for key in ("model", "capabilities", "memory", "identity"):
        if key in runtime_context:
            ordered_payload[key] = runtime_context[key]

    for key, value in runtime_context.items():
        if key not in ordered_payload:
            ordered_payload[key] = value

    model_instructions = (prompt_instructions.get("model_instructions") or "").strip()
    response_instructions = (prompt_instructions.get("response_instructions") or "").strip()

    prompt_parts = [
        part
        for part in (
            model_instructions,
            response_instructions,
            json.dumps(ordered_payload, indent=2),
        )
        if part
    ]

    return "\n\n".join(prompt_parts)
