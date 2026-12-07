"""One bounded public snapshot per database, refreshed outside request handlers."""

from concurrent.futures import ThreadPoolExecutor
import logging
import math
import pickle
from tempfile import TemporaryFile
from threading import Condition
import time
import weakref

from pythoncontent.cache_resources import CacheResources, CacheSettings, graph_size

logger = logging.getLogger(__name__)


class _DiskLimit(Exception):
    pass


class _LimitedWriter:
    """Stream pickle output directly to a private file within its admission cap."""

    def __init__(self, stream, limit):
        self.stream, self.limit, self.size = stream, limit, 0

    def write(self, data):
        if self.size + len(data) > self.limit:
            raise _DiskLimit
        written = self.stream.write(data)
        self.size += written
        return written


class PublicReadCache:
    def __init__(self, ttl_seconds=300, stale_seconds=86400, *, warmup=True,
                 clock=time.monotonic, resources=None):
        for name, value in (('ttl_seconds', ttl_seconds), ('stale_seconds', stale_seconds)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f'{name} must be finite and nonnegative')
        self.ttl_seconds, self.stale_seconds = ttl_seconds, stale_seconds
        self.warmup, self._clock = warmup, clock
        self.resources = resources if resources is not None else CacheResources()
        self._token = object()
        self._condition = Condition()
        self._value = self._spill = self._decoded = self._tier = None
        self._memory_bytes = self._disk_bytes = 0
        self._expires_at = self._retry_at = 0
        self._generation = 0
        self._loading = self._closed = False
        self._executor = None
        self._counters = dict(memory_hits=0, disk_hits=0, misses=0, refreshes=0,
                              rejections=0, disk_spills=0)

    @classmethod
    def from_environment(cls, env, *, resources=None):
        values = {}
        for name, default in (('ttl_seconds', 300), ('stale_seconds', 86400)):
            variable = 'CONTENT_CACHE_' + name.upper()
            try:
                value = float(env.get(variable, default))
                if not math.isfinite(value) or value < 0:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f'Invalid {variable}') from None
            values[name] = value
        warmup = env.get('CONTENT_CACHE_WARMUP', 'true').strip().lower()
        if warmup not in {'true', 'false', '1', '0'}:
            raise ValueError('Invalid CONTENT_CACHE_WARMUP')
        if resources is None:
            resources = CacheResources(CacheSettings.from_environment(env))
        return cls(**values, warmup=warmup in {'true', '1'}, resources=resources)

    def empty_copy(self):
        return type(self)(self.ttl_seconds, self.stale_seconds, warmup=self.warmup,
                          clock=self._clock, resources=self.resources)

    @staticmethod
    def _weak_reference(value):
        try:
            return weakref.ref(value)
        except TypeError:
            # Primitive test values need no persistent decoded holder.
            return None

    @staticmethod
    def _close_file(stream):
        if stream is not None:
            try:
                stream.close()
            except Exception as error:
                logger.warning('Public content spill cleanup failed (%s)', type(error).__name__)

    def _discard(self):
        """Caller holds the condition, excluding any file reader."""
        stream = self._spill
        self._value = self._spill = self._decoded = self._tier = None
        self._memory_bytes = self._disk_bytes = 0
        self.resources.release(self._token)
        self._close_file(stream)

    def _read_snapshot(self):
        if self._tier == 'memory':
            self._counters['memory_hits'] += 1
            return self._value
        value = self._decoded() if self._decoded is not None else None
        if value is None:
            # Holding the condition coalesces deserialization and protects the
            # private file from replacement/invalidation while it is read.
            self._spill.seek(0)
            value = pickle.load(self._spill)
            self._decoded = self._weak_reference(value)
        self._counters['disk_hits'] += 1
        return value

    def get(self, load):
        if self.ttl_seconds == 0:
            with self.resources.build_lock:
                return load()
        while True:
            with self._condition:
                if self._closed:
                    raise RuntimeError('Public content cache is closed')
                now = self._clock()
                if self._tier is not None and now < self._expires_at + self.stale_seconds:
                    try:
                        value = self._read_snapshot()
                    except Exception as error:
                        logger.warning('Public content spill read failed (%s)', type(error).__name__)
                        self._discard()
                        self._retry_at = 0
                        continue
                    if now >= max(self._expires_at, self._retry_at) and not self._loading:
                        if self._executor is None:
                            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='content-refresh')
                        self._loading = True
                        self._counters['refreshes'] += 1
                        try:
                            self._executor.submit(self._refresh, load, self._generation)
                        except BaseException:
                            self._loading = False
                            self._condition.notify_all()
                            raise
                    return value
                if self._loading:
                    self._condition.wait()
                    continue
                self._loading = True
                self._counters['misses'] += 1
                generation = self._generation
            try:
                with self.resources.build_lock:
                    value = load()
                    current = self._publish(value, generation)
            except BaseException:
                with self._condition:
                    self._loading = False
                    self._condition.notify_all()
                raise
            with self._condition:
                self._loading = False
                self._condition.notify_all()
                if current and not self._closed and generation == self._generation:
                    return value
                # A committed edit during loading must win over the old snapshot.

    def _publish(self, value, generation):
        size = graph_size(value)
        with self._condition:
            if self._closed or generation != self._generation:
                return False
            if self.resources.reserve_memory(self._token, size):
                previous = self._spill
                self._value, self._tier = value, 'memory'
                self._spill = self._decoded = None
                self._memory_bytes, self._disk_bytes = size, 0
                self.resources.reserve_disk(self._token, 0)
                self._expires_at = self._clock() + self.ttl_seconds
                self._retry_at = 0
                self._close_file(previous)
                return True
        # Preparation does not mutate the old snapshot, expiry, or reservation.
        # Pickle accepts only data written by this process into this private file.
        stream = None
        try:
            stream = TemporaryFile(mode='w+b')
            writer = _LimitedWriter(stream, self.resources.disk_capacity(self._token))
            pickle.dump(value, writer, protocol=pickle.HIGHEST_PROTOCOL)
            stream.flush()
            with self._condition:
                if self._closed or generation != self._generation:
                    return False
                if self.resources.reserve_disk(self._token, writer.size):
                    previous = self._spill
                    self._spill, stream = stream, None
                    self._value, self._tier = None, 'disk'
                    self._decoded = self._weak_reference(value)
                    self._memory_bytes, self._disk_bytes = 0, writer.size
                    self.resources.reserve_memory(self._token, 0)
                    self._expires_at = self._clock() + self.ttl_seconds
                    self._retry_at = 0
                    self._counters['disk_spills'] += 1
                    self._close_file(previous)
                    return True
        except _DiskLimit:
            pass
        except Exception as error:
            logger.warning('Public content spill preparation failed (%s)', type(error).__name__)
        finally:
            self._close_file(stream)
        with self._condition:
            if self._closed or generation != self._generation:
                return False
            self._counters['rejections'] += 1
            self._retry_at = self._clock() + 30
            return True  # The caller can use this uncached candidate.

    def _refresh(self, load, generation):
        try:
            with self.resources.build_lock:
                value = load()
                self._publish(value, generation)
        except Exception as error:
            logger.warning('Public content refresh failed (%s)', type(error).__name__)
            with self._condition:
                if not self._closed and generation == self._generation:
                    self._retry_at = self._clock() + 30
        finally:
            with self._condition:
                self._loading = False
                self._condition.notify_all()

    def stats(self):
        with self._condition:
            return dict(self._counters, memory_bytes=self._memory_bytes, disk_bytes=self._disk_bytes)

    def invalidate(self):
        with self._condition:
            self._generation += 1
            self._discard()
            self._retry_at = 0
            self._condition.notify_all()

    def close(self):
        with self._condition:
            self._closed = True
            self._discard()
            self._condition.notify_all()
            executor = self._executor
            while self._loading:
                self._condition.wait()
        if executor is not None:
            executor.shutdown(wait=True)
