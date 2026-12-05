# denas-base

`denas-base` is the data layer for [DENAS](https://github.com/danieljnchen/denas-docs)
(Double Entry Accounting System), a small double-entry ledger backed by
DynamoDB. It's a Python library, not a service: it will define DENAS's
entities (ledgers, accounts, transactions and recurring rules), enforce the
accounting equation on every write, and read and write them against a
DynamoDB table. It's the source of truth for DENAS's data model, consumed by
the Lambda functions in
[denas-services](https://github.com/danieljnchen/denas-services).

> **Status:** pre-alpha. Nothing is implemented yet. The data model is being
> written up in
> [denas-docs](https://github.com/danieljnchen/denas-docs/tree/main/architecture).

## Repositories

| Repo | What it is |
| --- | --- |
| [denas-docs](https://github.com/danieljnchen/denas-docs) | User docs and architecture docs |
| [denas-services](https://github.com/danieljnchen/denas-services) | OpenTofu infrastructure and Lambda code you deploy |
| [denas-cli](https://github.com/danieljnchen/denas-cli) | The `denas` command line |
| [denas-base](https://github.com/danieljnchen/denas-base) | This repo: Python data layer and source of truth for the data model |

## Development

```bash
uv sync
uv run ruff check .
uv run pytest
```

Releases publish to PyPI when a `vX.Y.Z` tag matching `pyproject.toml`'s
version is pushed.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
