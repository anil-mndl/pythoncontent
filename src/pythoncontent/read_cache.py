"""One shared public snapshot per database, refreshed outside request handlers."""

from concurrent.futures import ThreadPoolExecutor
import logging
import math
from threading import Condition
import time

logger = logging.getLogger(__name__)


class PublicReadCache:
    def __init__(self, ttl_seconds=300, stale_seconds=86400, *, warmup=True, clock=time.monotonic):
        for name, value in (('ttl_seconds', ttl_seconds), ('stale_seconds', stale_seconds)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f'{name} must be finite and nonnegative')
        self.ttl_seconds, self.stale_seconds = ttl_seconds, stale_seconds
        self.warmup, self._clock = warmup, clock
        self._condition = Condition()
        self._value = None
        self._expires_at = self._retry_at = 0
        self._generation = 0
        self._loading = self._closed = False
        self._executor = None

    @classmethod
    def from_environment(cls, env):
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
        return cls(**values, warmup=warmup in {'true', '1'})

    def empty_copy(self):
        return type(self)(self.ttl_seconds, self.stale_seconds, warmup=self.warmup, clock=self._clock)

    def get(self, load):
        if self.ttl_seconds == 0:
            return load()
        while True:
            with self._condition:
                if self._closed:
                    raise RuntimeError('Public content cache is closed')
                now = self._clock()
                if self._value is not None and now < self._expires_at + self.stale_seconds:
                    if now >= max(self._expires_at, self._retry_at) and not self._loading:
                        if self._executor is None:
                            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='content-refresh')
                        self._loading = True
                        self._executor.submit(self._refresh, load, self._generation)
                    return self._value
                if self._loading:
                    self._condition.wait()
                    continue
                self._loading = True
                generation = self._generation
            try:
                value = load()
            except BaseException:
                with self._condition:
                    self._loading = False
                    self._condition.notify_all()
                raise
            with self._condition:
                self._loading = False
                self._condition.notify_all()
                if not self._closed and generation == self._generation:
                    self._value = value
                    self._expires_at = self._clock() + self.ttl_seconds
                    return value
                # A committed edit during loading must win over the old snapshot.

    def _refresh(self, load, generation):
        try:
            value = load()
            with self._condition:
                if not self._closed and generation == self._generation:
                    self._value = value
                    self._expires_at = self._clock() + self.ttl_seconds
        except Exception as error:
            logger.warning('Public content refresh failed (%s)', type(error).__name__)
            with self._condition:
                self._retry_at = self._clock() + 30
        finally:
            with self._condition:
                self._loading = False
                self._condition.notify_all()

    def invalidate(self):
        with self._condition:
            self._generation += 1
            self._value = None
            self._retry_at = 0
            self._condition.notify_all()

    def close(self):
        with self._condition:
            self._closed = True
            self._value = None
            self._condition.notify_all()
            executor = self._executor
            while self._loading:
                self._condition.wait()
        if executor is not None:
            executor.shutdown(wait=True)
