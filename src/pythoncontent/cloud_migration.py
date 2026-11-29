"""Copy original Laravel tables or import public content without replacing cloud data."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from psycopg import sql

from pythoncontent.config import load_environment
from pythoncontent.content_schema import validated_document
from pythoncontent.media_keys import assert_document_image_ownership
from pythoncontent.site_admin import create_site_registry
from pythoncontent.legacy_copy import (
    CopyError, constraint_statements, create_table_statement,
    foreign_key_statements, identity_next_value, prepare_snapshot, read_snapshot,
    verify_tables,
)

ARCHIVE_SCHEMA = 'public'
ARCHIVE_PREFIX = 'biog_legacy__'


def copy_archive(connection, tables, *, table_prefix=ARCHIVE_PREFIX):
    expected = {table_prefix + table.source.name for table in tables}
    names = {row[0] for row in connection.execute(
        'SELECT tablename FROM pg_tables WHERE schemaname=%s', (ARCHIVE_SCHEMA,))}
    names = ({name for name in names if name.startswith(table_prefix)}
             if table_prefix else names & expected)
    if names:
        if names != expected:
            raise CopyError('Existing archive schema does not match the source; nothing will be replaced')
        return verify_tables(connection, tables, schema=ARCHIVE_SCHEMA, table_prefix=table_prefix), True
    for table in tables:
        connection.execute(create_table_statement(table, schema=ARCHIVE_SCHEMA, table_prefix=table_prefix))
        if table.rows:
            columns = sql.SQL(', ').join(sql.Identifier(column.source.name) for column in table.columns)
            statement = sql.SQL('COPY {} ({}) FROM STDIN').format(
                sql.Identifier(ARCHIVE_SCHEMA, table_prefix + table.source.name), columns)
            with connection.cursor() as cursor:
                with cursor.copy(statement) as copier:
                    for row in table.rows:
                        copier.write_row(row)
    for table in tables:
        for statement in constraint_statements(table, schema=ARCHIVE_SCHEMA, table_prefix=table_prefix):
            connection.execute(statement)
    for table in tables:
        for statement in foreign_key_statements(table, schema=ARCHIVE_SCHEMA, table_prefix=table_prefix):
            connection.execute(statement)
        for column in table.columns:
            if column.source.extra.lower() == 'auto_increment':
                connection.execute(sql.SQL('ALTER TABLE {} ALTER COLUMN {} RESTART WITH {}').format(
                    sql.Identifier(ARCHIVE_SCHEMA, table_prefix + table.source.name), sql.Identifier(column.source.name),
                    sql.Literal(identity_next_value(table, column.source.name))))
    return verify_tables(connection, tables, schema=ARCHIVE_SCHEMA, table_prefix=table_prefix), False


def existing_fingerprints(connection, *, owned_tables=()):
    """Retain a value-free audit of unrelated preexisting public tables."""
    owned = {'agent_api_keys', *owned_tables}
    result = {}
    for (name,) in connection.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'"):
        if name in owned:
            continue
        rows = connection.execute(sql.SQL('SELECT to_jsonb(t) FROM {} t').format(sql.Identifier('public', name))).fetchall()
        hashes = sorted(hashlib.sha256(json.dumps(row[0], sort_keys=True, separators=(',', ':')).encode()).digest() for row in rows)
        result[name] = {'rows': len(rows), 'sha256': hashlib.sha256(b''.join(hashes)).hexdigest()}
    return result


def migrate_to_cloud(*, apply=False, tenant_id='default', site_id=None, include_archive=None):
    """Resolve one configured site before reading a snapshot or touching a database."""
    registry = create_site_registry()
    try:
        site = registry.get(site_id if site_id is not None else tenant_id)
        return _migrate_to_selected_site(site, apply=apply, include_archive=include_archive)
    finally:
        registry.close()


def _migrate_to_selected_site(site, *, apply=False, include_archive=None):
    # Imports are lazy: module inspection/tests never open a database connection.
    from pythoncontent.legacy_documents import convert_legacy
    from pythoncontent.runtime import initialize_schema

    tenant_id = site.tenant.id
    table_prefix = getattr(getattr(site, 'database', None), 'table_prefix', '')
    # The active sites use existing content_items; raw archives always require explicit opt-in.
    include_archive = False if include_archive is None else include_archive
    if apply and site.engine is None:
        raise ValueError('Cloud migration requires persistent PostgreSQL storage')
    snapshot = read_snapshot()
    tables = prepare_snapshot(snapshot)
    source = {table.source.name: [dict(zip(
        (column.source.name for column in table.columns), row, strict=True))
        for row in table.rows] for table in tables}
    converted = convert_legacy(source)
    documents = [validated_document(document) for document in converted.documents]
    for document in documents:
        assert_document_image_ownership(document, tenant_id)
    report = {
        'snapshot_at': snapshot.captured_at, 'archive_schema': ARCHIVE_SCHEMA, 'archive_prefix': table_prefix,
        'archive_included': include_archive, 'archive_copied': False,
        'archive_tables': len(tables) if include_archive else 0,
        'archive_rows': sum(len(table.rows) for table in tables) if include_archive else 0,
        'conversions': [item for table in tables for item in table.conversions],
        'public_documents': len(documents), 'conversion': converted.report,
        'applied': False, 'site': tenant_id, 'tenant_id': tenant_id,
    }
    if not apply:
        return report
    engine = site.engine
    with engine.begin() as transaction:
        transaction.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")
        transaction.exec_driver_sql("SET LOCAL statement_timeout = '120s'")
        transaction.exec_driver_sql('SELECT pg_advisory_xact_lock(831917414729)')
        raw = transaction.connection.driver_connection
        # Only tables this operation may write are exempt from the unrelated-data audit.
        owned_names = ({table.source.name for table in tables} if include_archive else
                       {'content_items'})
        owned_tables = {table_prefix + name for name in owned_names | {'content_items'}}
        before = existing_fingerprints(raw, owned_tables=owned_tables)
        archive, reused = (copy_archive(raw, tables, table_prefix=table_prefix)
                           if include_archive else ({}, False))
        initialize_schema(transaction, table_prefix=table_prefix)
        # A full copy already contains the original public rows and must remain byte-for-byte intact.
        inserted = (0 if include_archive or not documents else site.database.import_contents(
            documents, connection=transaction, skip_existing=True))
        if existing_fingerprints(raw, owned_tables=owned_tables) != before:
            raise CopyError('Preexisting cloud tables changed during migration')
        report.update(archive=archive, archive_reused=reused,
                      archive_copied=include_archive and not reused, inserted_contents=inserted,
                      preserved_contents=0 if include_archive else len(documents) - inserted,
                      aliases=len(converted.aliases), preexisting_tables=before, tenant_id=tenant_id)
    with engine.connect() as connection:
        connection.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")
        if include_archive:
            verify_tables(connection.connection.driver_connection, tables, schema=ARCHIVE_SCHEMA, table_prefix=table_prefix)
        if existing_fingerprints(connection.connection.driver_connection, owned_tables=owned_tables) != before:
            raise CopyError('Preexisting cloud table verification changed after commit')
    report.update(applied=True, verified_after_reconnect=True,
                  completed_at=datetime.now(timezone.utc).isoformat())
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', required=True, help='Configured target site ID')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--include-legacy-archive', action='store_true', default=None,
                        help='Also copy private legacy tables (explicit opt-in for every site)')
    parser.add_argument('--report', default='docs/pythoncontent/digitalocean-migration-report.json')
    args = parser.parse_args(argv)
    try:
        load_environment()
        report = migrate_to_cloud(apply=args.apply, site_id=args.site,
                                  include_archive=args.include_legacy_archive)
        if args.apply:
            path = Path(args.report)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n')
            temporary.replace(path)
        summary = {key: value for key, value in report.items() if key not in {'conversion', 'archive'}}
        summary['conversion'] = {key: value for key, value in report['conversion'].items()
                                 if key not in {'skipped', 'warnings'}}
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    except Exception as error:
        print('Cloud migration failed: ' + (str(error) if isinstance(error, CopyError) else type(error).__name__))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
