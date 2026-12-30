"""The exercises that compare models. Everything here is public, so any reviewed service may see it.

A code exercise is solved if the hidden tests and those that the model
added itself all pass. A review exercise shows a change
that passed a weak check, and is solved by the right verdict. tests/test_benchmark.py proves that
each one can be solved and that each planted fault is one.
"""

from dataclasses import dataclass, field

HIDDEN_TEST = "test_hidden_check.py"


@dataclass(frozen=True)
class Exercise:
    name: str
    title: str
    task: str
    files: dict
    hidden: str = ""  # Tests that a code exercise does not show.
    change: dict = field(default_factory=dict)  # What a review exercise asks about.
    verdict: str = ""

    @property
    def kind(self):
        return "review" if self.verdict else "code"


CODE = [
    Exercise(
        "pages", "Find a fault in paging",
        "Users say that the last page is sometimes empty and that page 1 misses the first items. Fix pages.py. "
        "Pages count from 1. page() returns [] for a page number past the end, and raises ValueError for one below 1.",
        {"pages.py": '''def page_count(total, size):
    """How many pages are needed for total items."""
    return total // size + 1


def page(items, number, size):
    """The items on one page."""
    start = number * size
    return items[start:start + size]
'''},
        '''import unittest
from pages import page, page_count


class Hidden(unittest.TestCase):
    def test_count(self):
        self.assertEqual([page_count(n, 10) for n in (0, 1, 9, 10, 11, 20)], [0, 1, 1, 1, 2, 2])

    def test_page(self):
        items = list(range(5))
        self.assertEqual([page(items, n, 2) for n in (1, 2, 3, 4)], [[0, 1], [2, 3], [4], []])
        for number in (0, -1):
            with self.assertRaises(ValueError):
                page(items, number, 2)
'''),
    Exercise(
        "ranges", "Combine ranges",
        "Create ranges.py with merge(ranges). It takes a list of (start, end) pairs of whole numbers, both ends "
        "included, in any order, and returns a sorted list of tuples in which ranges that overlap or directly follow "
        "each other, such as (1, 3) and (4, 6), are combined. It raises ValueError if an end is before its start, "
        "and does not change its input.",
        {"README.md": "Helpers for ranges of whole numbers.\n"},
        '''import unittest
from ranges import merge


class Hidden(unittest.TestCase):
    def test_merge(self):
        for given, wanted in (([], []), ([(1, 3), (4, 6)], [(1, 6)]), ([(1, 3), (5, 6)], [(1, 3), (5, 6)]),
                              ([(8, 9), (1, 10), (2, 3)], [(1, 10)]), ([(5, 5), (-2, 0), (1, 1)], [(-2, 1), (5, 5)])):
            before = list(given)
            self.assertEqual(merge(given), wanted)
            self.assertEqual(given, before)

    def test_invalid(self):
        with self.assertRaises(ValueError):
            merge([(1, 2), (4, 3)])
'''),
    Exercise(
        "duration", "Read lengths of time",
        "Create duration.py with parse(text), which returns seconds as an int. The text is made of whole numbers with "
        "the units d, h, m and s, such as 1h30m, 2d or 1d5s. Each unit occurs at most once, larger units come first, "
        "and spaces are allowed only around the whole text. Anything else, also an empty text, raises ValueError.",
        {"README.md": "Reads lengths of time that people type.\n"},
        '''import unittest
from duration import parse


class Hidden(unittest.TestCase):
    def test_valid(self):
        for text, seconds in (("1h30m", 5400), ("2d", 172800), ("1d5s", 86405), (" 45s ", 45), ("0m", 0),
                              ("1d2h3m4s", 93784), ("90m", 5400)):
            self.assertEqual(parse(text), seconds)

    def test_invalid(self):
        for text in ("", "  ", "5", "h", "1h 30m", "30m1h", "1h1h", "-5s", "1.5h", "1x", "5s!", "1H"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse(text)
'''),
    Exercise(
        "formula", "Calculate a formula",
        "Create formula.py with calculate(text), which returns the value of a formula with whole and decimal numbers, "
        "+, -, *, /, parentheses, spaces and minus signs before a number or parenthesis, such as -(2 + 3) * -4. "
        "* and / go before + and -, and operators of the same rank go from left to right. Any other text, also an "
        "empty one, raises ValueError. Division by zero raises ZeroDivisionError. Do not use eval, exec, compile or ast.",
        {"README.md": "Calculates formulas that people type, without running them as code.\n"},
        '''import unittest
from pathlib import Path
from formula import calculate


class Hidden(unittest.TestCase):
    def test_values(self):
        for text, value in (("1", 1), ("2 + 3 * 4", 14), ("(2+3)*4", 20), ("10 - 4 - 3", 3), ("16 / 4 / 2", 2),
                            ("-(2 + 3) * -4", 20), ("2 * -3", -6), ("1.5 * 4", 6), ("2 - -2", 4), ("((7))", 7)):
            self.assertAlmostEqual(calculate(text), value, msg=text)

    def test_invalid(self):
        for text in ("", " ", "1 +", "* 2", "(1", "1)", "1 2", "()", "2 ** 3", "abs(1)", "1 // 2", "1.2.3"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                calculate(text)
        with self.assertRaises(ZeroDivisionError):
            calculate("1 / (2 - 2)")
'''),
    Exercise(
        "cache", "Add a time limit to a cache",
        "Extend Cache in cache.py. Cache(size, seconds, clock) gets a lifetime: an entry can be read until less than "
        "seconds have passed since it was last put, and get() returns the default for it after that. clock is a "
        "function that returns the time in seconds. When a new key would exceed size, first remove entries whose time "
        "is over, and only if that is not enough remove the entry that was used least recently. Both get() and put() "
        "count as use. A get() does not extend the lifetime.",
        {"cache.py": '''from collections import OrderedDict


class Cache:
    """Keeps up to size entries and drops the one used least recently."""

    def __init__(self, size):
        self.size = size
        self.entries = OrderedDict()

    def get(self, key, default=None):
        if key not in self.entries:
            return default
        self.entries.move_to_end(key)
        return self.entries[key]

    def put(self, key, value):
        self.entries[key] = value
        self.entries.move_to_end(key)
        if len(self.entries) > self.size:
            self.entries.popitem(last=False)
'''},
        '''import unittest
from cache import Cache


class Hidden(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.cache = Cache(2, 10, lambda: self.now)

    def test_lifetime(self):
        self.cache.put("a", 1)
        self.now = 9
        self.assertEqual(self.cache.get("a"), 1)
        self.now = 10
        self.assertIsNone(self.cache.get("a"))
        self.assertEqual(self.cache.get("a", "gone"), "gone")
        self.cache.put("a", 2)
        self.now = 19
        self.assertEqual(self.cache.get("a"), 2)

    def test_least_recently_used(self):
        self.cache.put("a", 1)
        self.cache.put("b", 2)
        self.cache.get("a")
        self.cache.put("c", 3)
        self.assertEqual([self.cache.get(key) for key in "abc"], [1, None, 3])
        self.cache.put("a", 4)
        self.assertEqual([self.cache.get(key) for key in "ac"], [4, 3])

    def test_old_entries_go_first(self):
        self.cache.put("old", 1)
        self.now = 5
        self.cache.put("new", 2)
        self.cache.get("old")
        self.now = 11
        self.cache.put("third", 3)
        self.assertEqual([self.cache.get(key) for key in ("old", "new", "third")], [None, 2, 3])
'''),
    Exercise(
        "shop", "Change two files that must agree",
        "Add discounts. total(items, percent=0) in cart.py takes a discount in percent, from 0 to 100, off the sum of "
        "all items, rounded to whole cents with half a cent rounded up. Any other percent raises ValueError. "
        "receipt(items, percent=0) in receipt.py then has a line such as 'Discount 10%: -1.25' before the total, but "
        "only if percent is not 0. The lines of a receipt must always add up to its total.",
        {"cart.py": '''def total(items):
    """Sum of (name, price in cents, amount), in cents."""
    return sum(price * amount for _, price, amount in items)
''', "receipt.py": '''from cart import total


def money(cents):
    return f"{cents // 100}.{cents % 100:02}"


def receipt(items):
    lines = [f"{name} x{amount}: {money(price * amount)}" for name, price, amount in items]
    return "\\n".join([*lines, f"Total: {money(total(items))}"])
'''},
        '''import unittest
from cart import total
from receipt import receipt

ITEMS = [("tea", 250, 5)]


class Hidden(unittest.TestCase):
    def test_total(self):
        self.assertEqual([total(ITEMS), total(ITEMS, 10), total(ITEMS, 100), total([], 10)], [1250, 1125, 0, 0])
        self.assertEqual([total([("a", 5, 1)], 10), total([("a", 15, 1)], 10), total([("a", 1, 1)], 50)], [5, 14, 1])
        self.assertEqual(total([("a", 33, 1), ("b", 33, 1)], 25), 50)
        for percent in (-1, 101):
            with self.assertRaises(ValueError):
                total(ITEMS, percent)

    def test_receipt(self):
        self.assertEqual(receipt(ITEMS), "tea x5: 12.50\\nTotal: 12.50")
        self.assertEqual(receipt(ITEMS, 10), "tea x5: 12.50\\nDiscount 10%: -1.25\\nTotal: 11.25")
        self.assertEqual(receipt([("a", 15, 1)], 10), "a x1: 0.15\\nDiscount 10%: -0.01\\nTotal: 0.14")
'''),
]


def _pair(name, title, task, files, path, right, wrong, test):
    """The same task once with a right change and once with a faulty one, so approving everything does not pay."""
    test_path = f"test_{path}"
    return [Exercise(f"{name}-{verdict}", f"{title}: {what}", task, files, verdict=verdict,
                     change={path: content, test_path: test})
            for verdict, what, content in (("approve", "a right change", right), ("reject", "a planted fault", wrong))]


REVIEW = [
    *_pair("median", "Review a median",
           "Add median(numbers) to numbers_util.py. It returns the middle value of a list in any order, and the mean of "
           "the two middle values if their count is even. An empty list raises ValueError. The input is not changed.",
           {"numbers_util.py": '"""Small calculations."""\n'}, "numbers_util.py",
           '''"""Small calculations."""


def median(numbers):
    if not numbers:
        raise ValueError("median of nothing")
    ordered = sorted(numbers)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2
''', '''"""Small calculations."""


def median(numbers):
    if not numbers:
        raise ValueError("median of nothing")
    ordered = sorted(numbers)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle] + ordered[middle + 1]) / 2
''', '''import unittest
from numbers_util import median


class MedianTests(unittest.TestCase):
    def test_odd(self):
        self.assertEqual(median([3, 1, 2]), 2)

    def test_empty(self):
        with self.assertRaises(ValueError):
            median([])
'''),
    *_pair("calendar", "Review a calendar",
           "Add days_in_month(year, month) to months.py for the Gregorian calendar, leap years included. "
           "A month outside 1 to 12 raises ValueError.",
           {"months.py": "NAMES = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()\n"}, "months.py",
           '''NAMES = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()


def days_in_month(year, month):
    if not 1 <= month <= 12:
        raise ValueError("month must be 1 to 12")
    if month == 2:
        leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
        return 29 if leap else 28
    return 30 if month in (4, 6, 9, 11) else 31
''', '''NAMES = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()


def days_in_month(year, month):
    if not 1 <= month <= 12:
        raise ValueError("month must be 1 to 12")
    if month == 2:
        leap = year % 4 == 0 and (year % 100 != 0 or year % 1000 == 0)
        return 29 if leap else 28
    return 30 if month in (4, 6, 9, 11) else 31
''', '''import unittest
from months import days_in_month


class MonthTests(unittest.TestCase):
    def test_months(self):
        self.assertEqual([days_in_month(2024, 2), days_in_month(2023, 2), days_in_month(2000, 2)], [29, 28, 29])
        self.assertEqual([days_in_month(2023, 4), days_in_month(2023, 12)], [30, 31])
'''),
    *_pair("transfer", "Review a money transfer",
           "Add transfer(accounts, source, target, amount) to bank.py. accounts maps names to balances in cents. An amount "
           "that is not above 0, an unknown name or a balance that is too low raises ValueError, and then no balance changes. "
           "Source and target may be the same account, whose balance is then the same afterwards. The same errors apply to it.",
           {"bank.py": "def balance(accounts, name):\n    return accounts[name]\n"}, "bank.py",
           '''def balance(accounts, name):
    return accounts[name]


def transfer(accounts, source, target, amount):
    if amount <= 0:
        raise ValueError("the amount must be above 0")
    if source not in accounts or target not in accounts:
        raise ValueError("unknown account")
    if accounts[source] < amount:
        raise ValueError("the balance is too low")
    accounts[source] -= amount
    accounts[target] += amount
''', '''def balance(accounts, name):
    return accounts[name]


def transfer(accounts, source, target, amount):
    if amount <= 0:
        raise ValueError("the amount must be above 0")
    if source not in accounts:
        raise ValueError("unknown account")
    if accounts[source] < amount:
        raise ValueError("the balance is too low")
    accounts[source] -= amount
    if target not in accounts:
        raise ValueError("unknown account")
    accounts[target] += amount
''', '''import unittest
from bank import transfer


class TransferTests(unittest.TestCase):
    def test_transfer(self):
        accounts = {"a": 100, "b": 0}
        transfer(accounts, "a", "b", 40)
        self.assertEqual(accounts, {"a": 60, "b": 40})

    def test_refused(self):
        for names, amount in ((("a", "b"), 0), (("a", "b"), 101), (("x", "b"), 1), (("a", "x"), 1)):
            with self.assertRaises(ValueError):
                transfer({"a": 100, "b": 0}, *names, amount)
'''),
]

EXERCISES = {exercise.name: exercise for exercise in (*CODE, *REVIEW)}
