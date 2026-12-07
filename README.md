# denas-base

`denas-base` is the data layer for [DENAS](https://github.com/danieljnchen/denas-docs)
(Double Entry Accounting System), a small double-entry ledger backed by
DynamoDB. It's a Python library, not a service: it defines DENAS's
entities (ledgers, accounts, transactions and recurring rules), enforces the
accounting equation on every write, and reads and writes them against a
DynamoDB table. It's the source of truth for DENAS's data model, consumed by
the Lambda functions in
[denas-services](https://github.com/danieljnchen/denas-services).

> **Status:** pre-alpha, not yet released. The data model is described in
> [denas-docs](https://github.com/danieljnchen/denas-docs/tree/main/architecture).

## Usage

```python
import boto3
from aws_lambda_powertools import Logger

from denas_base.manager import DENASBase

denas = DENASBase(dynamodb_client=boto3.client("dynamodb"),
                  table_name="denas", logger=Logger())

denas.create_ledger(ledger_id="home", name="Home", description="",
                    currency="USD", decimals=2, creator="me")
denas.create_account(ledger_id="home", parent="Liabilities", name="Visa",
                     creator="me")
denas.create_account(ledger_id="home", parent="Expenses", name="Groceries",
                     creator="me")
denas.create_transaction(
    ledger_id="home", txn_date="2026-12-05", creator="me",
    lines=[{"account": "Expenses:Groceries", "amount": 8000},
           {"account": "Liabilities:Visa", "amount": 8000}])
denas.get_account(ledger_id="home", account="Expenses").total  # 8000
```

The manager's mixins (`src/denas_base/mixins/`) hold the operations, one
module per entity; their docstrings explain how each rule is enforced.
`delete_ledger()` is for operators only and must never be exposed through
denas-interface.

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
