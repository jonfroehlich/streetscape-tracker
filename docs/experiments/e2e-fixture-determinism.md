# E2E fixture determinism: can the committed fixture be pinned to the builder byte for byte?

**Ran:** 2026-12-01, against the committed `tests/e2e/fixture/` (27 files) before the #474 regeneration (`e0dfa84`) and after it (`5918434`, the fixture this PR commits) ·
**Verdict:** on the content everywhere, and on the raw bytes only where the stdlib's zlib is vanilla zlib.
Every vanilla-zlib environment re-deflates all 27 committed streams byte for byte, and each of the four that rebuilt the fixture got all 27 files byte-identical; the zlib-ng library deflates 2 of the 27 to different streams.

## The question

[#474](https://github.com/jonfroehlich/streetscape-tracker/issues/474): the committed e2e fixture had fallen behind its builder with every test green, because nothing compared the two.
A test that compares them can pin the decompressed content of each file, or its raw gzip bytes.
The raw pin is stronger (it also catches a fixture regenerated with a different deflate, which would churn every file on the next regeneration), but it is only sound if the raw bytes are a function of our code and pinned dependencies alone.
So the question is how far the bytes reproduce across the machines that run the suite, and what else they depend on.

## Method

`scripts/e2e_fixture_determinism.py`, once per environment, with every socket entry point replaced by a raiser for the whole run.
For each committed file it re-deflates the decompressed payload at level 9 (what `_normalize_for_commit` writes) with the stdlib's zlib and, where the `zlib-ng` package is importable, with zlib-ng, and compares each to the committed deflate stream.
Unless `--no-build`, it also runs `build_fixture.build(out_dir=...)` into a temp dir and classifies each file against the committed one as `same`, `payload` (the decompressed content differs) or `deflate_only`.
Each run writes its own block into `e2e-fixture-determinism_metrics.json`, keyed by environment, with a row per committed file.
The GitHub runner itself is read from the PR's first CI run, hand-recorded in `e2e-fixture-determinism_ci.json` (no committed code can produce it).

## Findings

| Environment (metrics key) | Python | pandas | zlib | Re-deflate reproduces | Rebuild `same` |
|---|---|---|---|---|---|
| `linux-amd64-ubuntu-26.04-system-python` | 3.14.4 | — | 1.3.1 | 27 of 27 | not run |
| `linux-arm64-container-requirements-lock` | 3.13.18 | 3.0.3 | 1.3.1 | 27 of 27 | 27 of 27 |
| `macos-arm64-repo-venv` | 3.14.8 | 3.0.1 | 1.2.12 | 27 of 27 | 27 of 27 |
| `macos-arm64-requirements-lock` | 3.11.15 | 3.0.3 | 1.2.12 | 27 of 27 | 27 of 27 |
| `macos-arm64-requirements-txt-unpinned` | 3.12.14 | 3.1.2 | 1.2.12 | 27 of 27 | 27 of 27 |
| `macos-arm64-zlib-ng-package` (zlib-ng 2.3.3) | 3.13.15 | — | 1.2.12 | stdlib 27 of 27, zlib-ng 25 of 27 | not run |

No run attempted the network (`network_attempts` is 0 in every block).
The rebuild took 1.00–1.24 s.

**Vanilla zlib reproduces every committed stream**, across zlib 1.2.12 and 1.3.1, four Python minor versions (3.11 to 3.14), three pandas releases (3.0.1, 3.0.3, 3.1.2), macOS and Linux, arm64 and amd64.
Linux amd64 under Ubuntu 26.04 is the image the CI runner currently uses, but its interpreter here is the distribution's, not the one `setup-python` installs, so it measures the zlib library and not the runner.

**The runner agrees.**
On the PR's first CI run (`ubuntu-26.04` image 20261122.9.1, `setup-python`'s CPython 3.11.18, 3.12.16, 3.13.18 and 3.14.10, pandas 3.0.3), both new tests passed on all four legs (`e2e-fixture-determinism_ci.json`).
The runner logs no zlib version, but the raw test fails by name on a zlib-ng interpreter when `CI` is set, so its passing means each interpreter's zlib is not zlib-ng and reproduced all 27 files byte for byte.

**zlib-ng does not.**
It reproduces all nine CSV streams (the `files` rows of `macos-arm64-zlib-ng-package`) and 25 of 27 files, and differs on `cities.json.gz` (2,384 deflate bytes vanilla, 2,388 zlib-ng) and `driving_plan.json.gz` (1,457 against 1,459).
A raw-byte pin therefore fails on an interpreter whose stdlib zlib is zlib-ng with no writer changed, which is why the raw test is gated on it and the content test is not.

**The content compare is not strictly zlib-independent either.**
Every summary's `data_file.size_bytes` records its data file as the writer first wrote it, FNAME header included, before `_normalize_for_commit` re-gzips it: the regenerated capture-history summary records 304 bytes against a 209-byte committed CSV, and all eight summaries that carry the field differ from their committed file by 81 to 95 bytes.
So a zlib that deflated a CSV's first write to a different length would move a JSON payload.
zlib-ng does not today, since every CSV stream it produced matched.

**Before the regeneration the rebuild found exactly the stale files** (`macos-arm64-repo-venv-stale-fixture-e0dfa84`, the fixture at `e0dfa84`): 25 `same` and 2 `payload`, the capture-history CSV (the `third_party` column) and its summary, whose `size_bytes` moved from 291 to 304.

## Decision

The test pair in `tests/test_e2e_fixture.py`: the decompressed content of every file compared everywhere, and the raw bytes compared on top where the stdlib zlib is vanilla zlib, skipped by name on zlib-ng locally and failed by name on zlib-ng under CI.
The fixture is regenerated on vanilla zlib.

## Caveats

- **The runner is measured only through the tests' verdict.**
  Its zlib version is not logged, so the CI record says "not zlib-ng, and reproduces the bytes", not which zlib.
  A runner image update can change that, and the raw test is what would say so.
- **No interpreter whose stdlib zlib IS zlib-ng was measured.**
  The zlib-ng rows come from the `zlib-ng` package's binding over the same payloads.
  That is the library such an interpreter would link (CPython 3.14's Windows binaries, distributions shipping zlib-ng-compat), but not that interpreter.
- **One fixture, small payloads.**
  The largest deflate stream is 2,384 bytes (`cities.json.gz` in each block's `files` rows).
  A different payload could diverge under zlib versions that agreed here.

## Replicating

```bash
python scripts/e2e_fixture_determinism.py --label macos-arm64-repo-venv
# an interpreter without the project's dependencies, with `pip install zlib-ng`:
python scripts/e2e_fixture_determinism.py --label macos-arm64-zlib-ng-package --no-build
# the pre-regeneration fixture, extracted under the gitignored experiments/ dir:
mkdir -p experiments/e2e-fixture-determinism/e0dfa84
git archive e0dfa84 tests/e2e/fixture | tar -x -C experiments/e2e-fixture-determinism/e0dfa84
python scripts/e2e_fixture_determinism.py --label macos-arm64-repo-venv-stale-fixture-e0dfa84 \
  --fixture-dir experiments/e2e-fixture-determinism/e0dfa84/tests/e2e/fixture
```

Each block's `command` field is the command that wrote it, with any absolute path outside the repo replaced by `<outside the repo>/<name>`.
The two containers mounted the repo read-only and wrote to a copy of the JSON outside it, whose blocks were then copied in unchanged.
