#!/usr/bin/env python3
"""Expose only the verified CS Race site's existing test-S3 configuration.

The four CS_S3_*_CONFIG secrets are CSV object-storage fixtures. The shared
admission ledger has separate credentials and must never be passed to PR UT.
This adapter preserves the legacy Race environment variables; it deliberately
does not set TEST_S3FS_CS, which would add live-S3 cases to every PR.
"""

import csv
import os
import re
import sys
from pathlib import Path


SITES = frozenset({"jed", "mty", "mnl2", "ruh"})
FIELDS = {
    "endpoint": "endpoint",
    "region": "region",
    "bucket": "bucket",
    "key-id": "apikey",
    "key-secret": "apisecret",
}


def parse_fixture(spec: str) -> dict[str, str]:
    if not spec or "\r" in spec or "\n" in spec:
        raise ValueError("missing or multiline CS test S3 fixture")
    try:
        rows = list(csv.reader([spec], strict=True, skipinitialspace=True))
    except csv.Error as exc:
        raise ValueError("invalid CS test S3 fixture CSV") from exc
    if len(rows) != 1:
        raise ValueError("invalid CS test S3 fixture CSV")
    parsed: dict[str, str] = {}
    for field in rows[0]:
        key, separator, value = field.partition("=")
        key = key.strip()
        if not separator or not key or key in parsed or "\r" in value or "\n" in value:
            raise ValueError("invalid or duplicate CS test S3 fixture field")
        parsed[key] = value.strip()
    if parsed.get("is-minio", "").lower() != "true":
        raise ValueError("CS test S3 fixture must declare is-minio=true")
    if any(not parsed.get(key) for key in FIELDS):
        raise ValueError("CS test S3 fixture is missing a required field")
    return {variable: parsed[field] for field, variable in FIELDS.items()}


def check_site(site: str, pool: str, runner_name: str) -> None:
    if site not in SITES or pool != f"cs-{site}-nc-n0-v1":
        raise ValueError("CS Race site does not match the reserved pool")
    if not re.fullmatch(re.escape(pool) + r"-.+-runner-.+", runner_name):
        raise ValueError("CS Race runner does not match the reserved site")


def main() -> int:
    try:
        site = os.environ.get("CS_S3_SITE", "")
        check_site(site, os.environ.get("CS_RACE_RUNNER", ""), os.environ.get("RUNNER_NAME", ""))
        config = parse_fixture(os.environ.get("CS_S3_CONFIG", ""))
        github_env = os.environ.get("GITHUB_ENV", "")
        if not github_env:
            raise ValueError("GITHUB_ENV is unavailable")
        # GitHub masks the whole secret, not necessarily values extracted from
        # it. Register each component before it enters the job environment.
        for value in config.values():
            print(f"::add-mask::{value}", flush=True)
        with Path(github_env).open("a", encoding="utf-8") as output:
            for name, value in config.items():
                output.write(f"{name}={value}\n")
    except ValueError as exc:
        print(f"CS Race S3 configuration error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
