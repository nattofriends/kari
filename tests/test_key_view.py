import unittest
from collections import namedtuple
from key_view import KeyViewList


class TestKeyViewList(unittest.TestCase):
    def test_initial_data_and_registration(self):
        initial = [{'id': 1, 'name': 'one'}, {'id': 2, 'name': 'two'}]
        kvl = KeyViewList(initial)
        by_id = kvl.register_itemgetter('id')
        by_name = kvl.register_itemgetter('name')

        self.assertEqual(by_id[1], {'id': 1, 'name': 'one'})
        self.assertEqual(by_id[2], {'id': 2, 'name': 'two'})
        self.assertEqual(by_name['one'], {'id': 1, 'name': 'one'})
        self.assertEqual(by_name['two'], {'id': 2, 'name': 'two'})

    def test_register_attrgetter(self):
        Item = namedtuple('Item', ['key', 'value'])
        a = Item(key='alpha', value=10)
        b = Item(key='beta', value=20)
        kvl = KeyViewList([a, b])
        by_key = kvl.register_attrgetter('key')

        self.assertIs(by_key['alpha'], a)
        self.assertIs(by_key['beta'], b)

    def test_append(self):
        kvl = KeyViewList()
        by_id = kvl.register_itemgetter('id')

        item1 = {'id': 'a', 'val': 1}
        item2 = {'id': 'b', 'val': 2}
        kvl.append(item1)
        kvl.append(item2)

        self.assertEqual(len(kvl), 2)
        self.assertIs(by_id['a'], item1)
        self.assertIs(by_id['b'], item2)

    def test_append_duplicate_rejected(self):
        kvl = KeyViewList()
        item = {'id': 'a', 'val': 1}
        kvl.append(item)
        with self.assertRaises(ValueError):
            kvl.append(item)

    def test_insert(self):
        kvl = KeyViewList([{'id': 'a'}, {'id': 'c'}])
        by_id = kvl.register_itemgetter('id')

        b = {'id': 'b'}
        kvl.insert(1, b)

        self.assertEqual(kvl[1], b)
        self.assertIs(by_id['b'], b)

        with self.assertRaises(ValueError):
            kvl.insert(0, b)

    def test_extend(self):
        kvl = KeyViewList()
        by_id = kvl.register_itemgetter('id')

        items = [{'id': 1}, {'id': 2}, {'id': 3}]
        kvl.extend(items)

        self.assertEqual(len(kvl), 3)
        for item in items:
            self.assertIs(by_id[item['id']], item)

    def test_setitem(self):
        old_item = {'id': 1, 'name': 'old'}
        new_item = {'id': 10, 'name': 'new'}
        kvl = KeyViewList([old_item])
        by_id = kvl.register_itemgetter('id')

        kvl[0] = new_item

        self.assertNotIn(1, by_id)
        self.assertIs(by_id[10], new_item)

    def test_delitem(self):
        item1 = {'id': 1}
        item2 = {'id': 2}
        kvl = KeyViewList([item1, item2])
        by_id = kvl.register_itemgetter('id')

        del kvl[0]

        self.assertNotIn(1, by_id)
        self.assertIs(by_id[2], item2)
        self.assertEqual(len(kvl), 1)

    def test_pop(self):
        item1 = {'id': 1}
        item2 = {'id': 2}
        kvl = KeyViewList([item1, item2])
        by_id = kvl.register_itemgetter('id')

        popped = kvl.pop()

        self.assertIs(popped, item2)
        self.assertNotIn(2, by_id)
        self.assertIs(by_id[1], item1)

    def test_remove(self):
        item1 = {'id': 1}
        item2 = {'id': 2}
        kvl = KeyViewList([item1, item2])
        by_id = kvl.register_itemgetter('id')

        kvl.remove(item1)

        self.assertNotIn(1, by_id)
        self.assertIs(by_id[2], item2)

    def test_remove_when_key_attribute_mutated(self):
        class MutableObj:
            def __init__(self, key):
                self.key = key

        obj = MutableObj('original')
        kvl = KeyViewList([obj])
        by_key = kvl.register_attrgetter('key')

        self.assertIs(by_key['original'], obj)

        # Mutate key directly on object
        obj.key = 'mutated'
        # Removing obj should still clean up view via fallback scanning
        kvl.remove(obj)

        self.assertNotIn('original', by_key)
        self.assertNotIn('mutated', by_key)
        self.assertEqual(len(by_key), 0)

    def test_clear(self):
        kvl = KeyViewList([{'id': 1}, {'id': 2}])
        by_id = kvl.register_itemgetter('id')

        kvl.clear()

        self.assertEqual(len(kvl), 0)
        self.assertEqual(len(by_id), 0)

    def test_refresh(self):
        item = {'id': 1, 'name': 'before'}
        kvl = KeyViewList([item])
        by_id = kvl.register_itemgetter('id')

        # Directly modifying view out of sync
        by_id.clear()
        self.assertEqual(len(by_id), 0)

        kvl.refresh()
        self.assertIs(by_id[1], item)


if __name__ == '__main__':
    unittest.main()
