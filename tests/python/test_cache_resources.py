"""Budgets account for owned state without following infrastructure globals."""

import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from pythoncontent import cache_resources



MiB = 1024 * 1024


def test_settings_default_and_explicit_page_allocation_leave_content_remainder():
    settings = cache_resources.CacheSettings.from_environment({})
    assert (settings.memory_max_bytes, settings.page_max_bytes, settings.content_max_bytes,
            settings.disk_max_bytes) == (128 * MiB, 32 * MiB, 96 * MiB, 256 * MiB)
    assert cache_resources.CacheSettings.from_environment({'PAGE_CACHE_MAX_BYTES': str(64 * MiB)}).content_max_bytes == 64 * MiB


@pytest.mark.parametrize('name,value', [
    ('CACHE_MEMORY_MAX_BYTES', 'secret-invalid'), ('PAGE_CACHE_MAX_BYTES', '0'),
    ('CONTENT_CACHE_MAX_BYTES', '-5'), ('CONTENT_CACHE_DISK_MAX_BYTES', '1.5'),
    ('CACHE_MEMORY_MAX_BYTES', True),
])
def test_settings_validate_positive_integers_without_exposing_values(name, value):
    with pytest.raises(ValueError) as error:
        cache_resources.CacheSettings.from_environment({name: value})
    assert name in str(error.value)
    assert str(value) not in str(error.value)


def test_settings_reject_overallocated_memory_without_values():
    with pytest.raises(ValueError) as error:
        cache_resources.CacheSettings.from_environment({
            'CACHE_MEMORY_MAX_BYTES': '41', 'PAGE_CACHE_MAX_BYTES': '30', 'CONTENT_CACHE_MAX_BYTES': '20'})
    assert 'CACHE_MEMORY_MAX_BYTES' in str(error.value)
    assert '41' not in str(error.value)


def test_owned_graph_counts_shared_pythoncontent_instances_once_and_stops_at_classes():
    from pythoncontent.public_catalog import PublicCatalog
    catalog = PublicCatalog(([], []))
    shared = bytearray(4096)
    catalog._nested_owned = {'left': shared, 'right': shared}
    base = cache_resources.graph_size(catalog)
    catalog._nested_owned['another'] = shared
    # Added key and dict growth are counted; the shared payload is not counted twice.
    assert 0 < cache_resources.graph_size(catalog) - base < 1024
    old = cache_resources.graph_size(catalog)
    catalog._class = PublicCatalog
    assert cache_resources.graph_size(catalog) - old < sys.getsizeof(PublicCatalog)
    assert cache_resources.graph_size(catalog) > sys.getsizeof(shared)


def test_reservations_replace_atomically_and_share_tenant_limits():
    settings = cache_resources.CacheSettings(128, 32, 96, 256)
    resources = cache_resources.CacheResources(settings)
    first, second = object(), object()
    assert resources.reserve_memory(first, 70)
    assert resources.reserve_memory(first, 70)
    assert resources.reserve_memory(first, 90)
    assert not resources.reserve_memory(second, 10)
    assert resources.stats()['content_bytes'] == 90
    assert resources.reserve_disk(first, 200)
    assert not resources.reserve_disk(second, 100)
    resources.release(first)
    assert resources.stats() == {'content_bytes': 0, 'disk_bytes': 0}
    with resources.build_lock:
        with resources.build_lock:
            pass


def test_parallel_reservations_cannot_overallocate():
    resources = cache_resources.CacheResources(cache_resources.CacheSettings(128, 32, 96, 256))
    tokens = [object() for _ in range(32)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        admitted = list(pool.map(lambda token: resources.reserve_memory(token, 10), tokens))
    assert sum(admitted) == 9
    assert resources.stats()['content_bytes'] == 90
