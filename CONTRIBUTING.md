# Contributing

## Development setup

Python 3.10 or newer is required. The runtime has no third-party dependencies.

```bash
python -m unittest discover -s tests -v
python app.py --demo
```

Open <http://127.0.0.1:8000>. Demo seeding only writes to an empty database.

## Before submitting a change

- Add or update tests for behaviour changes.
- Run `python -m unittest discover -s tests -v`.
- Run `ruff check .` when Ruff is available.
- Keep money as integer cents in storage and preserve audit events for ledger changes.
- Do not include credentials, real financial records, or local databases in commits.
- Describe configuration, migration, and security implications in the pull request.
