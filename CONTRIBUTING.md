# Contributing

Thanks for taking a look at C-Agent.

This project is currently `MVP-Alpha`, so the best contributions are the ones that make the runtime more truthful, more inspectable, and more useful with smaller local models.

## Good Contribution Areas

- stronger verifier logic
- better deliverable-shape enforcement
- clearer task decomposition behavior
- better memory reconciliation and unresolved follow-up handling
- safer and more useful MCP integrations
- better local-file grounding behavior
- better docs and reproducible setup guidance

## Development Notes

This OSS repo is a runnable runtime package, not the full internal source repo.

That means:

- some internal test and planning files are intentionally not shipped here
- `npm run build:dev` is a lightweight validation command in this package
- `npm run build:prod` is the main runtime-prep command

## Before Opening A PR

1. read [`README.md`](./README.md)
2. read [`ARCHITECTURE.md`](./ARCHITECTURE.md)
3. run:

```bash
npm run compile
```

4. if your change affects runtime setup, also run:

```bash
npm run build:prod
```

## Pull Request Guidance

Please keep changes focused.

Helpful PRs usually include:

- the problem being fixed
- why the current behavior is wrong or weak
- the expected runtime behavior after the change
- any tradeoffs or known limitations

## Contribution Style

Prefer changes that:

- improve truthful behavior over flashy behavior
- add structure instead of hidden magic
- make failures easier to understand
- preserve the controller-governed design
