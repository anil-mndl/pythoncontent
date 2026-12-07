"""Per-application retained-cache budgets and owned-object accounting."""

from dataclasses import dataclass
import sys
from threading import RLock
from types import FunctionType, MethodType, ModuleType


MiB = 1024 * 1024


def _positive_integer(name, value):
    try:
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValueError
        if isinstance(value, str) and not value.strip().isascii():
            raise ValueError
        result = int(value)
        if result <= 0:
            raise ValueError
        return result
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f'Invalid {name}') from None


@dataclass(frozen=True)
class CacheSettings:
    memory_max_bytes: int = 128 * MiB
    page_max_bytes: int = 32 * MiB
    content_max_bytes: int = 96 * MiB
    disk_max_bytes: int = 256 * MiB

    def __post_init__(self):
        for field, variable in (
            ('memory_max_bytes', 'CACHE_MEMORY_MAX_BYTES'),
            ('page_max_bytes', 'PAGE_CACHE_MAX_BYTES'),
            ('content_max_bytes', 'CONTENT_CACHE_MAX_BYTES'),
            ('disk_max_bytes', 'CONTENT_CACHE_DISK_MAX_BYTES'),
        ):
            object.__setattr__(self, field, _positive_integer(variable, getattr(self, field)))
        if self.page_max_bytes + self.content_max_bytes > self.memory_max_bytes:
            raise ValueError('Invalid CACHE_MEMORY_MAX_BYTES, PAGE_CACHE_MAX_BYTES, CONTENT_CACHE_MAX_BYTES allocation')

    @classmethod
    def from_environment(cls, env):
        total = _positive_integer('CACHE_MEMORY_MAX_BYTES', env.get('CACHE_MEMORY_MAX_BYTES', 128 * MiB))
        page = _positive_integer('PAGE_CACHE_MAX_BYTES', env.get('PAGE_CACHE_MAX_BYTES', 32 * MiB))
        content = _positive_integer('CONTENT_CACHE_MAX_BYTES', env.get('CONTENT_CACHE_MAX_BYTES', total - page))
        disk = _positive_integer('CONTENT_CACHE_DISK_MAX_BYTES', env.get('CONTENT_CACHE_DISK_MAX_BYTES', 256 * MiB))
        return cls(total, page, content, disk)


def graph_size(value):
    """Count owned containers and pythoncontent instance state once per graph.

    Classes, functions, modules and external instance state are infrastructure,
    rather than state owned by a prepared public catalog.
    """
    seen = set()
    pending = [value]
    size = 0
    while pending:
        item = pending.pop()
        identity = id(item)
        if identity in seen or isinstance(item, (type, FunctionType, MethodType, ModuleType)):
            continue
        seen.add(identity)
        size += sys.getsizeof(item)
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            pending.extend(item)
        elif type(item).__module__.startswith('pythoncontent.'):
            state = getattr(item, '__dict__', None)
            if state is not None:
                pending.append(state)
            for base in type(item).__mro__:
                slots = getattr(base, '__slots__', ())
                if isinstance(slots, str):
                    slots = (slots,)
                for name in slots:
                    if name not in {'__dict__', '__weakref__'} and hasattr(item, name):
                        pending.append(getattr(item, name))
    return size


class CacheResources:
    """Share content reservations across tenants; page bytes have a fixed slice."""

    def __init__(self, settings=None):
        self.settings = settings or CacheSettings()
        self.build_lock = RLock()
        self._lock = RLock()
        self._memory = {}
        self._disk = {}
        self._memory_bytes = self._disk_bytes = 0

    @staticmethod
    def graph_size(value):
        return graph_size(value)

    def _reserve(self, reservations, counter, token, size, limit):
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError('Invalid cache reservation size')
        with self._lock:
            total = getattr(self, counter) - reservations.get(token, 0) + size
            if total > limit:
                return False
            if size:
                reservations[token] = size
            else:
                reservations.pop(token, None)
            setattr(self, counter, total)
            return True

    def reserve_memory(self, token, size):
        return self._reserve(self._memory, '_memory_bytes', token, size, self.settings.content_max_bytes)

    def reserve_disk(self, token, size):
        return self._reserve(self._disk, '_disk_bytes', token, size, self.settings.disk_max_bytes)

    def disk_capacity(self, token):
        with self._lock:
            return self.settings.disk_max_bytes - self._disk_bytes + self._disk.get(token, 0)

    def release(self, token):
        with self._lock:
            self._memory_bytes -= self._memory.pop(token, 0)
            self._disk_bytes -= self._disk.pop(token, 0)

    def stats(self):
        with self._lock:
            return {'content_bytes': self._memory_bytes, 'disk_bytes': self._disk_bytes}
