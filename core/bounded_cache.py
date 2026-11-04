"""Small FIFO caches. Updating an existing key does not extend its lifetime."""
from collections import OrderedDict


class BoundedCache(OrderedDict):
    def __init__(self, maxsize=512):
        super().__init__()
        if maxsize < 1:
            raise ValueError("maxsize must be positive")
        self.maxsize = maxsize

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        while len(self) > self.maxsize:
            self.popitem(last=False)
