"""`corelata qualify` (CRL-318): test the models this site runs on the shipped suites, print how
each role did and keep a dated record for `corelata doctor` and the Settings page. The parser is
with the other database commands (`corelata.cli_ops`)."""

import argparse
import asyncio
import sys

from corelata.bench.qualify import QualifyError, format_comparison, format_record, qualify
from corelata.cli_ops import EXIT_FAILED, EXIT_OK, _load, _with_db
from corelata.config import ConfigError
from corelata.llm.registry import build_backends
from corelata.pipeline import load_run_pack
from corelata.prompts.check import validate_prompts
from corelata.prompts.library import PromptLibrary
from corelata.qualification import QualificationRecord
from corelata.store import qualifications
from corelata.store.db import Database

EXIT_NOT_QUALIFIED = 3


async def _latest(db: Database) -> dict[str, QualificationRecord]:
    async with db.session() as s:
        return await qualifications.latest(s)


async def _keep(db: Database, records: list[QualificationRecord]) -> None:
    async with db.session() as s, s.begin():
        await qualifications.add(s, records)


def run(args: argparse.Namespace) -> int:
    if not 1 <= args.concurrency <= 16:
        raise ConfigError("--concurrency must be between 1 and 16")
    if args.out is not None and args.out.exists() and not args.out.is_dir():
        raise ConfigError(f"--out {args.out} is not a directory")
    cfg = _load(args)
    prompts = PromptLibrary(cfg.prompts_dir)
    validate_prompts(cfg, prompts)
    pack = load_run_pack(cfg, None)
    kept = cfg.database.url() is not None
    if not kept and args.compare:
        raise ConfigError(
            f"--compare needs the database that keeps the records: set {cfg.database.url_env}"
        )
    # before any model call: a database that can't keep the result is no reason to test for hours
    previous = _with_db(cfg, _latest) if kept else {}
    backends = build_backends(cfg)

    async def go() -> list[QualificationRecord]:
        try:
            return await qualify(
                cfg,
                backends=backends,
                prompts=prompts,
                pack=pack,
                concurrency=args.concurrency,
                out_dir=args.out,
                progress=lambda line: print(line, file=sys.stderr, flush=True),
            )
        finally:
            for backend in backends.values():
                await backend.aclose()

    try:
        records = asyncio.run(go())
    except QualifyError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_FAILED
    print("\n".join(format_record(r) for r in records), end="")
    if args.compare:
        print()
        print("\n".join(format_comparison(previous.get(r.role), r) for r in records), end="")
    sys.stdout.flush()
    if kept:
        _with_db(cfg, lambda db: _keep(db, records))
    else:
        print(
            f"warning: not recorded: {cfg.database.url_env} is not set, so corelata doctor and "
            "the Settings page can't show this result",
            file=sys.stderr,
        )
    return EXIT_OK if all(r.passed for r in records) else EXIT_NOT_QUALIFIED
