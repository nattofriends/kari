from collections import UserList
from functools import wraps
from operator import attrgetter
from operator import itemgetter
from threading import RLock


def locked(fn):
    @wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self.lock:
            return fn(self, *args, **kwargs)
    return wrapper


class KeyViewList(UserList):

    class KeyView(dict):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.backing = None
            self.key = None
            self.lock = None

        @classmethod
        def create(cls, backing, key):
            obj = cls((key(item), item) for item in backing.data)
            obj.backing = backing
            obj.key = key
            obj.lock = backing.lock
            return obj

        @locked
        def add(self, item):
            self[self.key(item)] = item

        @locked
        def remove(self, item):
            key_val = self.key(item)
            if key_val in self and self[key_val] == item:
                del self[key_val]
            else:
                to_delete = [k for k, v in self.items() if v == item]
                for k in to_delete:
                    del self[k]

        @locked
        def extend(self, items):
            for item in items:
                self.add(item)

        @locked
        def refresh(self):
            self.clear()
            self.extend(self.backing)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.lock = RLock()
        self.views = []

    @locked
    def register(self, key):
        view = KeyViewList.KeyView.create(backing=self, key=key)
        self.views.append(view)
        return view

    def register_itemgetter(self, item):
        return self.register(key=itemgetter(item))

    def register_attrgetter(self, item):
        return self.register(key=attrgetter(item))

    @locked
    def refresh(self):
        # Ideally, we wouldn't need this...
        for view in self.views:
            view.clear()
            view.extend(self.data)

    @locked
    def __setitem__(self, i, item):
        old_item = self.data[i]
        self.data[i] = item

        for view in self.views:
            view.remove(old_item)
            view.add(item)

    @locked
    def __delitem__(self, i):
        item = self.data[i]
        del self.data[i]

        for view in self.views:
            view.remove(item)

    @locked
    def append(self, item):
        if item in self.data:
            raise ValueError("Duplicate items are not supported")

        self.data.append(item)

        for view in self.views:
            view.add(item)

    @locked
    def insert(self, i, item):
        if item in self.data:
            raise ValueError("Duplicate items are not supported")

        self.data.insert(i, item)

        for view in self.views:
            view.add(item)

    @locked
    def pop(self, i=-1):
        item = self.data.pop(i)

        for view in self.views:
            view.remove(item)

        return item

    @locked
    def remove(self, item):
        self.data.remove(item)

        for view in self.views:
            view.remove(item)

    @locked
    def clear(self):
        self.data.clear()

        for view in self.views:
            view.clear()

    @locked
    def extend(self, other):
        super().extend(other)

        for view in self.views:
            view.extend(other)
