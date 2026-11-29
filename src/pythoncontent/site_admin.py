"""Manage exactly one explicitly selected site's content database."""

import argparse
import json
from pathlib import Path

from pythoncontent.config import load_environment
from pythoncontent.content_schema import validated_document
from pythoncontent.media_keys import assert_document_image_ownership
from pythoncontent.runtime import initialize_schema


def create_site_registry():
    # Lazy import keeps CLI inspection independent of application startup.
    from pythoncontent.site_runtime import SiteRuntimeRegistry
    from pythoncontent.tenancy import TenantRegistry

    return SiteRuntimeRegistry.from_environment(TenantRegistry.from_environment())


def site_status(site):
    reachable = bool(site.database.ping())
    count = site.database.list_content_summaries(page_size=1)['total'] if reachable else None
    return {'site': site.tenant.id, 'backend': site.database.backend, 'theme': site.theme,
            'reachable': reachable, 'documents': count}


def import_documents(site, documents):
    """Validate the complete batch and create it atomically, preserving existing edits."""
    if site.engine is None:
        raise ValueError('JSON imports require persistent PostgreSQL storage')
    if not isinstance(documents, list) or not documents:
        raise ValueError('Import must contain a document or a nonempty array of documents')
    payloads = [validated_document(document) for document in documents]
    identities = [(payload['kind'], payload['slug']) for payload in payloads]
    if len(set(identities)) != len(identities):
        raise ValueError('Duplicate content identities in import')
    for payload in payloads:
        assert_document_image_ownership(payload, site.tenant.id)
    site.database.import_contents(payloads)
    return {'site': site.tenant.id, 'imported_documents': len(payloads)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', required=True, help='Configured site ID')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status', help='Read the selected site connection status and document count')
    commands.add_parser('init-schema', help='Initialize schema only in the selected database')
    importer = commands.add_parser('import-json', aliases=['import'], help='Atomically create JSON documents')
    importer.add_argument('path', type=Path)
    args = parser.parse_args(argv)
    registry = None
    try:
        load_environment()
        registry = create_site_registry()
        site = registry.get(args.site)
        if args.command == 'status':
            report = site_status(site)
        elif args.command == 'init-schema':
            if site.engine is None:
                raise ValueError('Schema initialization requires PostgreSQL storage')
            initialize_schema(site.engine, table_prefix=site.database.table_prefix)
            report = {'site': site.tenant.id, 'schema_initialized': True}
        else:
            value = json.loads(args.path.read_text())
            report = import_documents(site, value if isinstance(value, list) else [value])
        print(json.dumps(report, indent=2))
        return 0
    except Exception as error:
        # Database, configuration, and document exceptions can embed secrets or raw content.
        print('Site management failed: ' + type(error).__name__)
        return 1
    finally:
        if registry is not None:
            registry.close()


if __name__ == '__main__':
    raise SystemExit(main())
