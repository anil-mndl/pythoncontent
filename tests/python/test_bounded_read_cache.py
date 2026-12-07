"""Memory admission, private spill storage and shared snapshot lifetimes."""

from concurrent.futures import ThreadPoolExecutor
import gc
import os
from threading import Event
import weakref

import pytest

from pythoncontent.cache_resources import CacheResources, CacheSettings, graph_size
from pythoncontent.public_catalog import PublicCatalog
from pythoncontent.read_cache import PublicReadCache


def resources(memory=4096, disk=65536):
    return CacheResources(CacheSettings(memory + 1024, 1024, memory, disk))


def catalog(padding=16384):
    value = PublicCatalog(([], []))
    value._test_padding = bytearray(padding)
    return value


def wait_for_refresh(cache):
    with cache._condition:
        assert cache._condition.wait_for(lambda: not cache._loading, timeout=3)


def test_memory_admission_and_near_capacity_replacement_count_only_new_reservation():
    first, second = catalog(), catalog()
    owner = resources(memory=max(graph_size(first), graph_size(second)) + 10)
    now = [0]
    cache = PublicReadCache(ttl_seconds=1, clock=lambda: now[0], resources=owner)
    try:
        assert cache.get(lambda: first) is first
        assert cache.get(lambda: None) is first
        assert cache.stats()['memory_hits'] == 1
        now[0] = 1
        assert cache.get(lambda: second) is first
        wait_for_refresh(cache)
        assert cache.get(lambda: None) is second
        assert owner.stats()['content_bytes'] == graph_size(second)
        assert cache.stats()['disk_bytes'] == 0
    finally:
        cache.close()
    assert owner.stats() == {'content_bytes': 0, 'disk_bytes': 0}


def test_oversized_catalog_spills_privately_and_avoids_database_rebuilds():
    owner = resources()
    cache = PublicReadCache(resources=owner)
    calls = []
    def load():
        calls.append(1)
        return catalog()
    try:
        initial = cache.get(load)
        original = weakref.ref(initial)
        assert cache.stats()['memory_bytes'] == 0
        assert 0 < cache.stats()['disk_bytes'] <= owner.settings.disk_max_bytes
        assert os.fstat(cache._spill.fileno()).st_mode & 0o777 == 0o600
        del initial
        gc.collect()
        assert original() is None
        decoded = cache.get(load)
        assert isinstance(decoded, PublicCatalog)
        assert cache.get(load) is decoded
        assert len(calls) == 1
        assert cache.stats()['disk_hits'] == 2
        ref = weakref.ref(decoded)
        del decoded
        gc.collect()
        assert ref() is None
    finally:
        spill = cache._spill
        cache.close()
    assert spill.closed
    assert owner.stats() == {'content_bytes': 0, 'disk_bytes': 0}


def test_concurrent_disk_readers_share_actual_catalog_and_release_it(monkeypatch):
    import pythoncontent.read_cache as module
    cache = PublicReadCache(resources=resources())
    cache.get(catalog)
    gc.collect()
    original = module.pickle.load
    entered, release = Event(), Event()
    calls = []
    def read(stream):
        calls.append(1)
        entered.set()
        assert release.wait(timeout=3)
        return original(stream)
    monkeypatch.setattr(module.pickle, 'load', read)
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(cache.get, catalog) for _ in range(8)]
            assert entered.wait(timeout=2)
            release.set()
            values = [future.result(timeout=3) for future in futures]
        assert all(value is values[0] for value in values)
        assert len(calls) == 1
        ref = weakref.ref(values[0])
        del values, futures
        gc.collect()
        assert ref() is None
    finally:
        release.set()
        cache.close()


def test_multiple_tenants_share_memory_and_disk_without_evicting_valid_catalogs():
    first = catalog()
    owner = resources(memory=graph_size(first) + 10)
    a, b = PublicReadCache(resources=owner), PublicReadCache(resources=owner)
    try:
        assert a.empty_copy().resources is owner
        assert a.get(lambda: first) is first
        retained = a.stats()['memory_bytes']
        assert isinstance(b.get(catalog), PublicCatalog)
        assert a.stats()['memory_bytes'] == retained
        assert b.stats()['memory_bytes'] == 0
        assert b.stats()['disk_bytes'] > 0
        assert a.get(lambda: None) is first
        a.invalidate()
        assert owner.stats()['content_bytes'] == 0
        b.invalidate()
        assert owner.stats()['disk_bytes'] == 0
    finally:
        a.close()
        b.close()


def test_cold_rejection_returns_uncached_and_serializes_subsequent_reads():
    owner = resources(memory=1, disk=1)
    cache = PublicReadCache(resources=owner)
    entered, release = Event(), Event()
    calls = []
    active = [0, 0]
    def load():
        active[0] += 1
        active[1] = max(active)
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert release.wait(timeout=3)
        active[0] -= 1
        return 'cannot fit'
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(cache.get, load)
            assert entered.wait(timeout=2)
            others = [pool.submit(cache.get, load) for _ in range(2)]
            release.set()
            assert [f.result(timeout=3) for f in [first, *others]] == ['cannot fit'] * 3
        assert len(calls) == 3
        assert active[1] == 1
        assert cache.stats()['rejections'] == 3
        assert cache.stats()['misses'] == 3
        assert cache.stats()['memory_hits'] == cache.stats()['disk_hits'] == 0
        assert owner.stats() == {'content_bytes': 0, 'disk_bytes': 0}
    finally:
        release.set()
        cache.close()


def test_rejected_refresh_preserves_original_stale_window_and_backs_off():
    now = [0]
    owner = resources(memory=100, disk=10)
    cache = PublicReadCache(ttl_seconds=10, stale_seconds=20, clock=lambda: now[0], resources=owner)
    calls = []
    def load():
        calls.append(1)
        return 'old' if len(calls) == 1 else 'new' * 10000
    try:
        assert cache.get(load) == 'old'
        now[0] = 10
        assert cache.get(load) == 'old'
        wait_for_refresh(cache)
        now[0] = 11
        assert cache.get(load) == 'old'
        assert len(calls) == 2
        now[0] = 30
        assert cache.get(load) == 'new' * 10000
        assert len(calls) == 3
        assert cache._expires_at == 10
        assert cache.stats()['rejections'] == 2
    finally:
        cache.close()


def test_corrupt_spill_is_discarded_and_rebuilt_without_leaking_reservation():
    owner = resources()
    cache = PublicReadCache(resources=owner)
    calls = []
    def load():
        calls.append(1)
        return catalog()
    try:
        cache.get(load)
        gc.collect()
        spill = cache._spill
        spill.seek(0)
        spill.write(b'corrupt')
        spill.truncate()
        assert isinstance(cache.get(load), PublicCatalog)
        assert len(calls) == 2
        assert spill.closed
        assert owner.stats()['disk_bytes'] == cache.stats()['disk_bytes']
    finally:
        cache.close()


def test_failed_serialization_preserves_previous_spill_and_expiration(monkeypatch):
    import pythoncontent.read_cache as module
    now = [0]
    owner = resources()
    cache = PublicReadCache(ttl_seconds=10, clock=lambda: now[0], resources=owner)
    try:
        cache.get(catalog)
        before = owner.stats()
        old = cache._spill
        def fail(value, stream, **kwargs):
            stream.write(b'partial')
            raise OSError('sensitive temporary path')
        monkeypatch.setattr(module.pickle, 'dump', fail)
        now[0] = 10
        assert isinstance(cache.get(catalog), PublicCatalog)
        wait_for_refresh(cache)
        assert cache._spill is old and not old.closed
        assert cache._expires_at == 10
        assert owner.stats() == before
    finally:
        cache.close()


def test_invalidation_during_spill_preparation_rejects_old_generation(monkeypatch):
    import pythoncontent.read_cache as module
    entered, release = Event(), Event()
    original = module.pickle.dump
    count = []
    def dump(value, stream, **kwargs):
        count.append(1)
        if len(count) == 1:
            entered.set()
            assert release.wait(timeout=3)
        return original(value, stream, **kwargs)
    monkeypatch.setattr(module.pickle, 'dump', dump)
    owner = resources()
    cache = PublicReadCache(resources=owner)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            request = pool.submit(cache.get, catalog)
            assert entered.wait(timeout=2)
            cache.invalidate()
            release.set()
            assert isinstance(request.result(timeout=3), PublicCatalog)
        assert len(count) == 2
        assert owner.stats()['disk_bytes'] == cache.stats()['disk_bytes']
    finally:
        release.set()
        cache.close()


@pytest.mark.parametrize('value', [None, 0, False, {'nested': [1, 2, 3]}, ['large'] * 100])
def test_nonweakrefable_primitives_remain_safe_on_disk(value):
    cache = PublicReadCache(resources=resources(memory=1))
    try:
        assert cache.get(lambda: value) == value
        assert cache.get(lambda: pytest.fail('disk hit must not rebuild')) == value
        assert cache.stats()['disk_hits'] == 1
    finally:
        cache.close()


def test_link_discovery_does_not_mutate_retained_catalog_graph():
    from pythoncontent.mock_data import sample_documents
    value = PublicCatalog((list(enumerate(sample_documents().values())), []))
    before = graph_size(value)
    first = value.link_discovery()
    second = value.link_discovery()
    assert first is not second
    assert first.candidates(['Elon Musk']) == second.candidates(['Elon Musk'])
    assert graph_size(value) == before


def test_equal_size_disk_replacement_reuses_own_reservation_and_closes_old_file():
    import pickle
    first, second = catalog(), catalog()
    limit = max(len(pickle.dumps(first, protocol=pickle.HIGHEST_PROTOCOL)),
                len(pickle.dumps(second, protocol=pickle.HIGHEST_PROTOCOL))) + 10
    owner = resources(memory=1, disk=limit)
    now = [0]
    cache = PublicReadCache(ttl_seconds=1, resources=owner, clock=lambda: now[0])
    try:
        assert cache.get(lambda: first) is first
        old = cache._spill
        now[0] = 1
        assert cache.get(lambda: second) is first
        wait_for_refresh(cache)
        assert old.closed
        assert cache._spill is not old
        assert cache.get(lambda: None) is second
        assert cache.stats()['rejections'] == 0
        assert owner.stats()['disk_bytes'] <= limit
    finally:
        cache.close()


def test_shared_disk_limit_rejects_another_tenant_without_disturbing_its_neighbor():
    import pickle
    first, second = catalog(), catalog()
    size = len(pickle.dumps(first, protocol=pickle.HIGHEST_PROTOCOL))
    owner = resources(memory=1, disk=size + 10)
    a, b = PublicReadCache(resources=owner), PublicReadCache(resources=owner)
    try:
        assert a.get(lambda: first) is first
        old = a._spill
        assert b.get(lambda: second) is second
        assert b.stats()['rejections'] == 1
        assert b.stats()['disk_bytes'] == 0
        assert a._spill is old and not old.closed
        assert owner.stats()['disk_bytes'] == a.stats()['disk_bytes']
    finally:
        a.close()
        b.close()


def test_cancelled_load_releases_waiters_and_shared_build_lock():
    cache = PublicReadCache(resources=resources())
    class Cancelled(BaseException):
        pass
    def cancelled():
        raise Cancelled
    try:
        with pytest.raises(Cancelled):
            cache.get(cancelled)
        assert not cache._loading
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(cache.get, lambda: 'recovered').result(timeout=3) == 'recovered'
    finally:
        cache.close()


def test_caches_share_build_guard_and_nested_builds_are_reentrant():
    owner = resources(memory=65536)
    a, b = PublicReadCache(resources=owner), PublicReadCache(resources=owner)
    entered, release = Event(), Event()
    second_entered = Event()
    def first():
        with owner.build_lock:
            entered.set()
            assert release.wait(timeout=3)
            return 'first'
    def second():
        second_entered.set()
        return 'second'
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(a.get, first)
            assert entered.wait(timeout=2)
            two = pool.submit(b.get, second)
            assert not second_entered.wait(timeout=0.05)
            release.set()
            assert one.result(timeout=3) == 'first'
            assert two.result(timeout=3) == 'second'
    finally:
        release.set()
        a.close()
        b.close()


def test_failed_spill_publication_preserves_old_file_and_reservations(monkeypatch):
    owner = resources(memory=1)
    now = [0]
    cache = PublicReadCache(ttl_seconds=1, resources=owner, clock=lambda: now[0])
    try:
        cache.get(catalog)
        old = cache._spill
        before = owner.stats()
        def reject(token, size):
            raise OSError('private publication detail')
        monkeypatch.setattr(owner, 'reserve_disk', reject)
        now[0] = 1
        assert isinstance(cache.get(catalog), PublicCatalog)
        wait_for_refresh(cache)
        assert cache._spill is old and not old.closed
        assert cache._expires_at == 1
        assert owner.stats() == before
    finally:
        cache.close()
