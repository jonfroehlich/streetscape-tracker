# Contributing

## Setup

```bash
python3 -m venv .venv            # Windows: python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
```

## Before you push

```bash
pytest                           # fast, no network
ruff check .
ruff format --check .
```

If you changed `www/` (see [`docs/frontend.md`](docs/frontend.md)), also run its checks (Node 22):

```bash
cd www
npm ci
npm run lint
npm test
```

The browser tests are separate: see [`tests/e2e/README.md`](tests/e2e/README.md).

## Proposing a change

- Open an issue first for anything beyond a small fix, then a pull request against `main`.
- Read [`docs/provider-access.md`](docs/provider-access.md) before changing how, or how fast, we call a provider's API.
  A block stops collection for everyone, and a missed month cannot be collected later.
- Write up any measured question in [`docs/experiments/`](docs/experiments/README.md), including negative results.
- In Markdown, put one sentence on each line.

## Retaking the README images

Install Playwright and Chromium as [`tests/e2e/README.md`](tests/e2e/README.md#running-locally) describes, then:

```bash
python scripts/take_readme_screenshots.py
```

Look at each image, and check that its alt text and caption in the README are still true.
The diagram, `docs/images/readme/how-it-works.svg`, is edited by hand.
