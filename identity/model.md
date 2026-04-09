# Selected Model Summary

Selected model: `qwen2.5:3b`

Why this model:

- Lighter and faster for iterative controller-workflow testing.
- A good way to stress whether the micro-run design stays useful on a smaller local model.

Current limitations:

- More likely to drift or generalize if prompts are too broad.
- Keep tool use explicit and schema-driven.
- Break longer work into smaller steps.
- Validate important conclusions before acting on them.
