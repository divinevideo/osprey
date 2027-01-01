#!/usr/bin/env python3
"""Verify that every column in Osprey's ClickHouse schema exists in coreconfig production."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# ORDER BY (__time, __action_id) primary-key columns live in CREATE TABLE
# (base/init-schema-job.yaml) and are not repeated in additive ALTER statements.
PRIMARY_KEY_COLUMNS = frozenset({'__time', '__action_id'})

CREATE_TABLE_RE = re.compile(
    r'CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+(?:osprey\.)?osprey_events\s*\((.*?)\)\s*ENGINE\s*=',
    re.DOTALL | re.IGNORECASE,
)
CREATE_COL_RE = re.compile(r'^\s*`([^`]+)`\s+', re.MULTILINE)
ALTER_COL_RE = re.compile(
    r'ALTER\s+TABLE\s+(?:osprey\.)?osprey_events\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+`([^`]+)`',
    re.IGNORECASE,
)


def _strip_sql_comments(sql: str) -> str:
    return re.sub(r'--[^\n]*', '', sql)


def extract_columns(text: str) -> set[str]:
    """Extract backtick-quoted osprey_events column names from CREATE/ALTER DDL."""
    cleaned = _strip_sql_comments(text)
    columns: set[str] = set()

    for match in CREATE_TABLE_RE.finditer(cleaned):
        body = match.group(1)
        for line in body.splitlines():
            stripped = line.strip()
            if not stripped or stripped.upper().startswith('INDEX '):
                continue
            col_match = CREATE_COL_RE.match(line)
            if col_match:
                columns.add(col_match.group(1))

    for match in ALTER_COL_RE.finditer(cleaned):
        columns.add(match.group(1))

    return columns


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--osprey-schema',
        type=Path,
        required=True,
        help='Path to divine/clickhouse-schema/001_osprey_events.sql',
    )
    parser.add_argument(
        '--coreconfig-prod-migration',
        type=Path,
        required=True,
        help='Path to coreconfig overlays/production/migrate-replicated.sh',
    )
    parser.add_argument(
        '--coreconfig-base-schema',
        type=Path,
        required=True,
        help='Path to coreconfig base/init-schema-job.yaml',
    )
    args = parser.parse_args(argv)

    osprey_columns = extract_columns(args.osprey_schema.read_text(encoding='utf-8'))
    prod_migration_columns = extract_columns(args.coreconfig_prod_migration.read_text(encoding='utf-8'))
    base_schema_columns = extract_columns(args.coreconfig_base_schema.read_text(encoding='utf-8'))

    if not osprey_columns:
        print(
            f'::error::Failed to parse any osprey_events columns from {args.osprey_schema}',
            file=sys.stderr,
        )
        return 1

    if not prod_migration_columns:
        print(
            f'::error::Failed to parse any osprey_events columns from {args.coreconfig_prod_migration}',
            file=sys.stderr,
        )
        return 1

    if not base_schema_columns:
        print(
            f'::error::Failed to parse any osprey_events columns from {args.coreconfig_base_schema}',
            file=sys.stderr,
        )
        return 1

    missing_pk = sorted((osprey_columns & PRIMARY_KEY_COLUMNS) - base_schema_columns)
    missing_prod = sorted((osprey_columns - PRIMARY_KEY_COLUMNS) - prod_migration_columns)
    missing = sorted(set(missing_pk) | set(missing_prod))

    if missing:
        missing_list = ', '.join(missing)
        print(
            '::error::Refusing to dispatch osprey-divine-worker: '
            f'{len(missing)} ClickHouse column(s) from {args.osprey_schema} are absent from '
            f'divine-iac-coreconfig production schema ({missing_list}). '
            'Merge and sync the osprey-clickhouse-schema migration in divine-iac-coreconfig first '
            'so ClickHouseOutputSink does not discard batches on unknown columns.',
            file=sys.stderr,
        )
        return 1

    print(
        f'Verified all {len(osprey_columns)} Osprey ClickHouse columns exist in '
        f'coreconfig production schema ({len(prod_migration_columns)} production ALTER columns, '
        f'{len(base_schema_columns)} base schema columns).'
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
