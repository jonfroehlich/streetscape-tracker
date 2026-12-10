"""Measure whether the committed e2e fixture's bytes reproduce here (issue #474).

``tests/test_e2e_fixture.py`` pins the committed ``tests/e2e/fixture/`` to what
``build_fixture.build()`` writes today, twice: on the decompressed content
everywhere, and on the raw gzip bytes where the stdlib zlib is vanilla zlib.
This script is the measurement behind that split, run once per environment.

For every committed artifact it records:

* whether this interpreter's stdlib zlib, deflating the committed payload at
  level 9 (what ``_normalize_for_commit`` writes), reproduces the committed
  deflate stream byte for byte;
* when the ``zlib-ng`` package is importable, whether zlib-ng at level 9
  produces the same stream, and both stream lengths when it does not;
* unless ``--no-build``, how a fresh ``build_fixture.build(out_dir=...)`` into
  a temp dir compares with the committed file: ``same``, ``payload`` (the
  decompressed content differs) or ``deflate_only``;
* for each summary carrying ``data_file.size_bytes``, that recorded size beside
  the committed data file's size, since the field records the file as its
  writer first wrote it, before the fixture's re-gzip.

Sockets are replaced by a raiser for the whole run, so the record also shows
that neither the measurement nor the build tries the network.

Each run writes only its own ``--label`` block into the metrics JSON and leaves
the other environments' blocks as they were::

    python scripts/e2e_fixture_determinism.py --label macos-arm64-repo-venv
    python scripts/e2e_fixture_determinism.py --label zlib-ng --no-build

``--no-build`` is for an interpreter without the project's dependencies (the
re-deflate half needs only the stdlib, and ``zlib-ng`` if present).
"""

import argparse
import contextlib
import gzip
import io
import json
import pathlib
import platform
import socket
import sys
import tempfile
import time
import zlib
from datetime import date

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURE_DIR = ROOT / "tests" / "e2e" / "fixture"
DEFAULT_METRICS = ROOT / "docs" / "experiments" / "e2e-fixture-determinism_metrics.json"

# _normalize_for_commit writes gzip.GzipFile's default level.
LEVEL = 9
# Header written by _normalize_for_commit: no optional fields, so a fixed 10 bytes.
GZIP_HEADER_BYTES = 10
GZIP_TRAILER_BYTES = 8


class NetworkAttempt(RuntimeError):
    pass


_network_attempts = []


def _refuse(*args, **kwargs):
    _network_attempts.append(repr(args[:2]))
    raise NetworkAttempt("this measurement makes no network call")


def _block_network():
    socket.socket.connect = _refuse
    socket.socket.connect_ex = _refuse
    socket.create_connection = _refuse
    socket.getaddrinfo = _refuse


def _deflate(compressobj, payload):
    c = compressobj(LEVEL, zlib.DEFLATED, -15)
    return c.compress(payload) + c.flush()


def _zlib_ng_compressobj():
    try:
        from zlib_ng import zlib_ng
    except ImportError:
        return None, None
    return zlib_ng.compressobj, zlib_ng.ZLIBNG_VERSION


def measure_redeflate(fixture_dir):
    """Per committed file: does each available deflate reproduce its stream?"""
    ng_compressobj, ng_version = _zlib_ng_compressobj()
    files = {}
    for path in sorted(fixture_dir.iterdir()):
        raw = path.read_bytes()
        if len(raw) < GZIP_HEADER_BYTES + GZIP_TRAILER_BYTES or raw[:4] != b"\x1f\x8b\x08\x00":
            raise SystemExit(
                f"{path.name} is not a flag-free deflate gzip member; the fixed header length does not hold"
            )
        stream = raw[GZIP_HEADER_BYTES:-GZIP_TRAILER_BYTES]
        payload = gzip.decompress(raw)
        stdlib = _deflate(zlib.compressobj, payload)
        row = {
            "file_bytes": len(raw),
            "deflate_bytes": len(stream),
            "stdlib_reproduces": stdlib == stream,
        }
        if ng_compressobj is not None:
            ng = _deflate(ng_compressobj, payload)
            row["zlib_ng_reproduces"] = ng == stream
            row["zlib_ng_deflate_bytes"] = len(ng)
        files[path.name] = row
    return files, ng_version


def _classify(committed, built):
    if committed == built:
        return "same"
    if gzip.decompress(committed) != gzip.decompress(built):
        return "payload"
    return "deflate_only"


def measure_build(fixture_dir):
    """Build into a temp dir and classify every file against the committed one."""
    sys.path.insert(0, str(ROOT))
    from tests.e2e import build_fixture

    with tempfile.TemporaryDirectory(prefix="e2e-fixture-determinism-") as tmp:
        out = pathlib.Path(tmp) / "fixture"
        started = time.perf_counter()
        with contextlib.redirect_stdout(io.StringIO()):
            returned = pathlib.Path(build_fixture.build(out_dir=out))
        seconds = time.perf_counter() - started
        if returned.resolve() != out.resolve():
            raise SystemExit(f"build(out_dir={out}) returned {returned}")
        committed = {p.name for p in fixture_dir.iterdir()}
        built = {p.name for p in out.iterdir()}
        verdicts = {
            name: _classify((fixture_dir / name).read_bytes(), (out / name).read_bytes())
            for name in sorted(committed & built)
        }
    counts = {
        v: sum(1 for x in verdicts.values() if x == v) for v in ("same", "payload", "deflate_only")
    }
    return {
        "seconds": round(seconds, 2),
        "only_committed": sorted(committed - built),
        "only_built": sorted(built - committed),
        "counts": counts,
        "not_same": {name: v for name, v in verdicts.items() if v != "same"},
    }


def measure_size_bytes(fixture_dir):
    """``data_file.size_bytes`` as recorded, beside the committed data file's size."""
    rows = {}
    for path in sorted(fixture_dir.glob("*.json.gz")):
        document = json.loads(gzip.decompress(path.read_bytes()))
        data_file = document.get("data_file") if isinstance(document, dict) else None
        if not isinstance(data_file, dict) or "size_bytes" not in data_file:
            continue
        sibling = fixture_dir / path.name.replace(".json.gz", ".csv.gz")
        rows[path.name] = {
            "recorded_size_bytes": data_file["size_bytes"],
            "committed_data_file_bytes": sibling.stat().st_size if sibling.is_file() else None,
        }
    return rows


def environment():
    env = {
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "zlib_runtime_version": zlib.ZLIB_RUNTIME_VERSION,
        "stdlib_zlib_is_zlib_ng": hasattr(zlib, "ZLIBNG_VERSION")
        or "zlib-ng" in zlib.ZLIB_RUNTIME_VERSION,
    }
    try:
        import pandas

        env["pandas"] = pandas.__version__
    except ImportError:
        env["pandas"] = None
    return env


def _portable(path):
    """A parsed path as it may be committed: repo-relative and POSIX, or a placeholder.

    A path under the repo is written relative to it; any other path (a scratch
    dir, a container mount, a relative path that climbs out of the repo) is
    replaced by a placeholder, so the metrics JSON never records where on
    someone's machine it was measured.
    """
    resolved = pathlib.Path(path).resolve()
    if resolved.is_relative_to(ROOT):
        return resolved.relative_to(ROOT).as_posix()
    return f"<outside the repo>/{resolved.name}"


def _command(args):
    """The command that wrote a block, rebuilt from the PARSED arguments.

    Built from ``args`` rather than echoed from argv, so ``--flag=/abs/path``
    and ``..`` paths are scrubbed like any other path and a non-path value such
    as the label is recorded exactly as given.
    """
    parts = ["python scripts/e2e_fixture_determinism.py", "--label", args.label]
    if args.no_build:
        parts.append("--no-build")
    if args.metrics.resolve() != DEFAULT_METRICS.resolve():
        parts += ["--metrics", _portable(args.metrics)]
    if args.fixture_dir.resolve() != FIXTURE_DIR.resolve():
        parts += ["--fixture-dir", _portable(args.fixture_dir)]
    return " ".join(parts)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", required=True, help="the environment's key in the metrics JSON")
    parser.add_argument(
        "--no-build", action="store_true", help="re-deflate only; skip build_fixture"
    )
    parser.add_argument("--metrics", type=pathlib.Path, default=DEFAULT_METRICS)
    parser.add_argument(
        "--fixture-dir",
        type=pathlib.Path,
        default=FIXTURE_DIR,
        help="the committed fixture to measure (default tests/e2e/fixture); e.g. an older commit's, "
        "extracted with `git archive`",
    )
    args = parser.parse_args(argv)

    _network_attempts.clear()
    _block_network()
    fixture_dir = args.fixture_dir.resolve()
    files, ng_version = measure_redeflate(fixture_dir)
    block = {
        "measured_on": date.today().isoformat(),
        "command": _command(args),
        "fixture_dir": _portable(fixture_dir),
        "environment": environment(),
        "zlib_ng_package": ng_version,
        "files_committed": len(files),
        "stdlib_reproduces": sum(r["stdlib_reproduces"] for r in files.values()),
        "zlib_ng_reproduces": (
            sum(r["zlib_ng_reproduces"] for r in files.values()) if ng_version else None
        ),
        "zlib_ng_differs": (
            {
                name: {
                    "vanilla_deflate_bytes": r["deflate_bytes"],
                    "zlib_ng_deflate_bytes": r["zlib_ng_deflate_bytes"],
                }
                for name, r in files.items()
                if not r["zlib_ng_reproduces"]
            }
            if ng_version
            else None
        ),
        "stdlib_differs": sorted(name for name, r in files.items() if not r["stdlib_reproduces"]),
        "build": None if args.no_build else measure_build(fixture_dir),
        "size_bytes": measure_size_bytes(fixture_dir),
        "network_attempts": len(_network_attempts),
        "files": files,
    }

    metrics = json.loads(args.metrics.read_text(encoding="utf-8")) if args.metrics.is_file() else {}
    metrics["_about"] = {
        "experiment": "e2e-fixture-determinism",
        "writeup": "docs/experiments/e2e-fixture-determinism.md",
        "generated_by": "scripts/e2e_fixture_determinism.py --label <environment> [--no-build], once per environment",
        "note": (
            "One block per environment, each written by its own run of the script; a run "
            "replaces only its own label. Measured against the committed tests/e2e/fixture/ "
            "at the commit the writeup names. Timings are wall-clock on the measuring machine."
        ),
    }
    environments = metrics.setdefault("environments", {})
    environments[args.label] = block
    metrics["environments"] = dict(sorted(environments.items()))
    args.metrics.parent.mkdir(parents=True, exist_ok=True)
    args.metrics.write_text(json.dumps(metrics, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                args.label: {
                    k: block[k] for k in ("stdlib_reproduces", "zlib_ng_reproduces", "build")
                }
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
