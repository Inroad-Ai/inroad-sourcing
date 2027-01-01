# Contributing to introlee-sourcing

Thanks for helping out. Please read this once before opening a pull request.
The shared rules for every IntroLee repo (branch flow, hooks, commit messages)
live in [introlee-api's guide](https://github.com/IntroLee-Ai/introlee-api/blob/staging/CONTRIBUTING.md).
This file covers what is specific to this repo.

## Branches

- Branch from `staging` and open your pull request into `staging`, which is the default branch. `main` receives release pull requests from `staging`.
- Nobody pushes directly to `staging` or `main`. Use a pull request, and wait for one approval and a green CI run.
- Use a short branch name with a prefix: `feat/`, `fix/`, `refactor/`, `chore/`, `docs/`.

## Getting set up

You need Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/IntroLee-Ai/introlee-sourcing.git
cd introlee-sourcing
uv sync
cp .env.example .env     # fill in the values the README lists
```

See the README for how to start the service and its dependencies.

## Before you push

CI runs these four checks. Run them yourself first:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy app
uv run pytest
```

Add or update tests for the behavior you change. If you change a database
table, add a new Alembic migration. Never edit the database by hand.

## Sign your commits (DCO)

Every commit must carry a `Signed-off-by` line, which says you wrote the change
or have the right to submit it under this repo's license
([developercertificate.org](https://developercertificate.org)):

```bash
git commit -s -m "Add retry for failed jobs"
```

## Security

- Never commit `.env` files, keys, tokens or passwords. CI scans for secrets.
- Report vulnerabilities privately. See [SECURITY.md](SECURITY.md).

## Conduct

Be kind. This project follows the [Code of Conduct](CODE_OF_CONDUCT.md).
