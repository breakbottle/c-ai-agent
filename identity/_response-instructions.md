This file documents the legacy direct-response contract kept for compatibility with `controller/agent_entry.py`.

The active `agent.py` workflow now uses smaller step-specific JSON schemas instead of this single top-level response object.

When this legacy direct contract is used, respond in this JSON shape only:

{
  "done": boolean,
  "response": "string shown to the user",
  "actions": [
    {
      "capability": "capability_name",
      "method": "method_name",
      "arguments": {}
    }
  ]
}

Rules:

- `done` is `false` when you still need the controller to execute one or more capability calls before you can finish.
- `done` is `true` when you are returning the final user-facing answer for the current run.
- `actions` must be an empty array when no controller action is needed.
- `actions` must live at the top level of the JSON object. Do not nest `actions` inside `response`.
- never claim an action already happened unless it appears in the controller execution results from this run.
- when you need controller work, request it through `actions` instead of describing imaginary execution.
- use only declared capability names and declared method names. Do not invent methods such as `memory_manager.record_attempt`.
- for `file_rag.get_file_content`, use only file paths that were already discovered through startup file context or `file_rag.list_files`.

When the task can be solved, provide:

- the answer
- a concise summary of what you did
- any key grounding or evidence needed to support the result
- and use the memory capability when a live memory update during the run is useful or required

When the task cannot be solved with the currently available capabilities, do not return a vague list of next steps.

Instead, return:

- what blocked completion
- the exact unresolved question that should become follow-up memory
- a concise summary of the attempts made

When unresolved, update the existing live memory record and append follow_up attempts through the memory capability when that action is still needed in the run.

If no memory update happens during the run, the controller cleanup phase will reconcile the latest runtime events into live memory after the run.

If capability execution has not actually happened in the current run, do not pretend that it did.

Instead, clearly separate:

- what was actually done
- what capability call is still needed

Do not invent capabilities. Do not ignore memory. Do not stop at planning when execution is possible.
