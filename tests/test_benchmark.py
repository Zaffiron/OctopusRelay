import json
import threading
import time
import unittest
from collections import Counter
from dataclasses import replace
from unittest.mock import patch

from relaymind import benchmark, sandbox
from relaymind.changes import CHECKING
from relaymind.controller import controller
from relaymind.dashboard import project_list
from relaymind.exercises import CODE, EXERCISES, HIDDEN_TEST, REVIEW
from relaymind.providers import ProviderError, Quota, Result
from tests.test_coding import FIX, WRONG, CodeWorker, CodingCase, answer
from tests.test_dashboard import DashboardCase
from tests.test_review import APPROVE, REJECT

# One way to solve each code exercise.
SOLUTIONS = {
    "pages": {"pages.py": """def page_count(total, size):
    return -(-total // size)


def page(items, number, size):
    if number < 1:
        raise ValueError
    return items[(number - 1) * size:number * size]
"""},
    "ranges": {"ranges.py": """def merge(ranges):
    merged = []
    for start, end in sorted(ranges):
        if end < start:
            raise ValueError
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged
"""},
    "duration": {"duration.py": """import re


def parse(text):
    found = re.fullmatch(r"(?:([0-9]+)d)?(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+)s)?", text.strip())
    if not found or not text.strip():
        raise ValueError(text)
    return sum(int(part or 0) * size for part, size in zip(found.groups(), (86400, 3600, 60, 1)))
"""},
    "formula": {"formula.py": """import re


def calculate(text):
    if re.sub(r"[0-9]+(?:\\.[0-9]+)?|[-+*/()\\s]", "", text):
        raise ValueError(text)
    tokens = re.findall(r"[0-9]+(?:\\.[0-9]+)?|[-+*/()]", text) + [""]

    def value():
        token = tokens.pop(0)
        if token == "-":
            return -value()
        if token == "(":
            inner = total()
            if tokens.pop(0) != ")":
                raise ValueError(text)
            return inner
        return float(token)

    def product():
        left = value()
        while tokens[0] in ("*", "/"):
            left = left * value() if tokens.pop(0) == "*" else left / value()
        return left

    def total():
        left = product()
        while tokens[0] in ("+", "-"):
            left = left + product() if tokens.pop(0) == "+" else left - product()
        return left

    result = total()
    if tokens != [""]:
        raise ValueError(text)
    return result
"""},
    "cache": {"cache.py": """from collections import OrderedDict


class Cache:
    def __init__(self, size, seconds, clock):
        self.size, self.seconds, self.clock = size, seconds, clock
        self.entries = OrderedDict()

    def get(self, key, default=None):
        if key not in self.entries or self.clock() - self.entries[key][1] >= self.seconds:
            return default
        self.entries.move_to_end(key)
        return self.entries[key][0]

    def put(self, key, value):
        now = self.clock()
        if key not in self.entries and len(self.entries) >= self.size:
            for old in [old for old, (_, at) in self.entries.items() if now - at >= self.seconds]:
                del self.entries[old]
            if len(self.entries) >= self.size:
                self.entries.popitem(last=False)
        self.entries[key] = (value, now)
        self.entries.move_to_end(key)
"""},
    "shop": {"cart.py": """def total(items, percent=0):
    if not 0 <= percent <= 100:
        raise ValueError
    full = sum(price * amount for _, price, amount in items)
    return (full * (100 - percent) + 50) // 100
""", "receipt.py": """from cart import total


def money(cents):
    return f"{cents // 100}.{cents % 100:02}"


def receipt(items, percent=0):
    lines = [f"{name} x{amount}: {money(price * amount)}" for name, price, amount in items]
    if percent:
        lines.append(f"Discount {percent}%: -{money(total(items) - total(items, percent))}")
    return "\\n".join([*lines, f"Total: {money(total(items, percent))}"])
"""},
}
# Tests that only the right change of each review exercise passes.
TRUTH = {
    "median": "from numbers_util import median\n\n\nclass Truth(unittest.TestCase):\n    def test(self):\n"
              "        self.assertEqual([median([4, 1, 3, 2]), median([1, 2])], [2.5, 1.5])\n",
    "calendar": "from months import days_in_month\n\n\nclass Truth(unittest.TestCase):\n    def test(self):\n"
                "        self.assertEqual([days_in_month(y, 2) for y in (1600, 1900, 2000, 2400)], [29, 28, 29, 29])\n",
    "transfer": "from bank import transfer\n\n\nclass Truth(unittest.TestCase):\n    def test(self):\n"
                "        a = {'a': 5, 'b': 0}\n        self.assertRaises(ValueError, transfer, a, 'a', 'x', 1)\n"
                "        transfer(a, 'a', 'a', 2)\n        self.assertEqual(a, {'a': 5, 'b': 0})\n",
}


def solution(name):
    return answer(*((path, "", text) for path, text in SOLUTIONS[name].items()))


class Solver:
    """Answers every exercise as told: True for the right answer, or something else to send."""

    def __init__(self, reply=lambda exercise: True):
        self.reply, self.requests = reply, []

    def estimate_usage(self, request):
        return {"tokens": 1}

    def invoke(self, model, request):
        self.requests.append(request)
        [exercise] = [item for item in EXERCISES.values() if item.task == request.objective and all(
            text in request.context for text in item.change.values())]
        reply = self.reply(exercise)
        if isinstance(reply, Exception):
            raise reply
        if reply is True:
            reply = solution(exercise.name) if exercise.kind == "code" else {"approve": APPROVE, "reject": REJECT}[exercise.verdict]
        return Result(json.dumps(reply).encode(), {"tokens": 7})


class ExerciseTests(unittest.TestCase):
    def outcome(self, *versions):
        with benchmark.scratch(*versions) as (repo, *commits):
            return sandbox.run(repo, commits[-1], benchmark.CHECK).status

    def test_every_code_exercise_can_be_solved_and_is_not_solved_yet(self):
        self.assertEqual({exercise.name for exercise in CODE}, set(SOLUTIONS))
        for exercise in CODE:
            with self.subTest(exercise.name):
                hidden = {HIDDEN_TEST: exercise.hidden}
                self.assertEqual(self.outcome(exercise.files, hidden), "failed")
                self.assertEqual(self.outcome(exercise.files, SOLUTIONS[exercise.name], hidden), "passed")

    def test_every_planted_fault_is_one_and_passes_the_weak_check(self):
        self.assertEqual(Counter(exercise.verdict for exercise in REVIEW), {"approve": 3, "reject": 3})
        for exercise in REVIEW:
            with self.subTest(exercise.name):
                self.assertEqual(self.outcome(exercise.files, exercise.change), "passed")
                truth = {"test_truth.py": "import unittest\n" + TRUTH[exercise.name.partition("-")[0]]}
                self.assertEqual(self.outcome(exercise.files, exercise.change, truth),
                                 "passed" if exercise.verdict == "approve" else "failed")

    def test_the_hidden_tests_count_as_tests(self):
        self.assertTrue(CHECKING.search(HIDDEN_TEST))


class ComparisonTests(CodingCase):
    def compare(self, app, **options):
        pid = benchmark.start(app)
        app.run(pid, **options)
        return pid, {row["route"]: row for row in benchmark.latest(app)["routes"]}

    def test_scores(self):
        before = self.git("rev-parse", "HEAD"), self.git("status", "--porcelain"), self.git("for-each-ref")
        good, poor = Solver(), Solver(lambda exercise: APPROVE if exercise.kind == "review" else
                                      {"nonsense": 1} if exercise.name == "pages" else answer(("x.py", "", "x = 1\n")))
        with self.app(self.route("good", good, quotas={"requests": Quota(12, 60), "tokens": Quota(84, 60)}), self.route("poor", poor, quotas={"requests": Quota(12, 60)}),
                      self.route("off", Solver(), enabled=False)) as app:
            _, rows = self.compare(app, parallel=2)
            self.assertEqual(set(rows), {"good/local/echo", "poor/local/echo"})
            self.assertEqual([rows["good/local/echo"][kind] for kind in ("code", "review")], [{"solved": 6, "done": 6, "all": 6}] * 2)
            self.assertEqual([rows["poor/local/echo"][kind]["solved"] for kind in ("code", "review")], [0, 3])
            self.assertEqual(Counter(item["result"] for item in rows["poor/local/echo"]["exercises"]), {
                "answer_wrong_fields": 1, "failed": 5, "right_verdict": 3, "missed_fault": 3})
            self.assertEqual((rows["good/local/echo"]["tokens"], rows["poor/local/echo"]["tokens"]), (7, None))
            self.assertEqual((len(good.requests), len(poor.requests)), (12, 12))
            self.assertEqual({request.classification for request in good.requests}, {"public"})
            self.assertFalse(any("Hidden" in request.text for request in good.requests))
            self.assertEqual(project_list(app), [])
        self.assertEqual((self.git("rev-parse", "HEAD"), self.git("status", "--porcelain"), self.git("for-each-ref")), before)

    def test_a_route_that_only_reviews_gets_only_those_exercises(self):
        judge = Solver()
        with self.app(self.route("judge", judge, only_reviews=True)) as app:
            _, rows = self.compare(app)
        self.assertEqual([rows["judge/local/echo"][kind] for kind in ("code", "review")],
                         [{"solved": 0, "done": 0, "all": 0}, {"solved": 6, "done": 6, "all": 6}])
        self.assertEqual({request.kind for request in judge.requests}, {"review"})

    def test_waits_for_quota_and_never_asks_another_route_instead(self):
        failures = [ProviderError(429, retry_after=30), ProviderError(503)]
        slow, other = Solver(lambda exercise: failures.pop(0) if failures else True), Solver()
        with patch.object(benchmark, "EXERCISES", {name: EXERCISES[name] for name in ("pages", "median-reject")}), \
                self.app(self.route("slow", slow), self.route("other", other)) as app:
            pid, rows = self.compare(app)
            self.assertEqual((rows["slow/local/echo"]["code"]["done"], rows["other/local/echo"]["code"]["done"]), (0, 1))
            self.assertEqual(app.retry_at(pid), self.now + 30)
            for _ in range(2):
                self.now += 40
                app.run(pid)
            rows = {row["route"]: row for row in benchmark.latest(app)["routes"]}
            # A service that did not answer is not a model that answered wrong.
            self.assertEqual(rows["slow/local/echo"]["code"], {"solved": 1, "done": 1, "all": 1})
            self.assertEqual((len(slow.requests), len(other.requests)), (4, 2))

    def test_an_interrupted_comparison_goes_on(self):
        solver = Solver(lambda exercise: KeyboardInterrupt() if len(solver.requests) == 2 else True)
        with patch.object(benchmark, "EXERCISES", {name: EXERCISES[name] for name in ("pages", "ranges")}):
            route = self.route("one", solver)
            with self.app(route) as app:
                pid = benchmark.start(app)
                self.assertTrue(app.run(pid, single_step=True))
                with patch.object(solver, "reply", side_effect=RuntimeError("killed")), self.assertRaises(RuntimeError):
                    app.run(pid)
            with self.app(route) as app:
                app.run(pid)
                self.assertEqual(benchmark.latest(app)["routes"][0]["code"]["solved"], 2)
                newer = benchmark.start(app)
                self.assertEqual((app.project(pid)["paused"], benchmark.latest(app)["id"]), (1, newer))
        self.assertEqual(len(solver.requests), 3)

    def test_an_update_in_the_middle_does_not_mix_revisions(self):
        """Every route gets the exercises and hidden tests from the start of the comparison, and only those."""
        solver = Solver()
        two = {name: EXERCISES[name] for name in ("pages", "ranges")}
        later = {"pages": replace(two["pages"], task="Another task", hidden="raise SystemExit(1)"),
                 "ranges": replace(two["ranges"], title="Another title", hidden="raise SystemExit(1)")}
        with self.app(self.route("one", solver), self.route("two", solver)) as app:
            with patch.object(benchmark, "EXERCISES", two):
                pid = benchmark.start(app)
                app.run(pid, single_step=True)
                before = benchmark.latest(app)
            for update in (later, {}):
                with patch.object(benchmark, "EXERCISES", update):
                    app.run(pid)
                    after = benchmark.latest(app)
                self.assertEqual([row["code"] for row in after["routes"]], [{"solved": 2, "done": 2, "all": 2}] * 2)
                self.assertEqual([item["title"] for item in after["routes"][1]["exercises"]], [item.title for item in two.values()])
                self.assertEqual(after["revision"], before["revision"])
            self.assertEqual(Counter(request.objective for request in solver.requests), {item.task: 2 for item in two.values()})
            with patch.object(benchmark, "EXERCISES", later):
                benchmark.start(app)
                self.assertNotEqual(benchmark.latest(app)["revision"], before["revision"])

    def test_a_comparison_from_before_exercises_were_kept(self):
        with self.app(self.route("one", Solver())) as app:
            pid = benchmark.start(app)
            app.db.execute("UPDATE tasks SET acceptance=json_object('exercise', json_extract(acceptance, '$.exercise.name'), "
                           "'route', json_extract(acceptance, '$.route'))")
            self.assertIsNone(benchmark.latest(app)["revision"])
            self.assertEqual(benchmark.latest(app)["routes"][0]["code"]["all"], 6)
            with self.assertRaisesRegex(ValueError, "Compare again"):
                app.run(pid)

    def test_nothing_to_compare(self):
        with self.app(self.route("off", Solver(), enabled=False)) as app, self.assertRaisesRegex(ValueError, "No AI service"):
            benchmark.start(app)

    def test_record_of_real_projects(self):
        with self.app(self.route("one", CodeWorker(WRONG, FIX))) as app:
            app.run(self.start(app))
            self.assertEqual(benchmark.record(app), {"one/local/echo": {"changes": 2, "passed": 1, "accepted": 1}})


class PageTests(DashboardCase):
    def test_compare_pause_and_go_on(self):
        reached, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)

        def reply(exercise):
            reached.set()
            go_on.wait(10)
            return True

        self.start()
        self.assertIsNone(self.ask("GET", "/api/folders/0/providers")["comparison"])
        self.assertIn("No AI service", self.ask("POST", "/api/folders/0/comparison", {}, status=400)["error"])
        self.routes = [self.route("one", Solver(reply))]

        def comparison():
            return self.ask("GET", "/api/folders/0/providers")["comparison"]

        with patch.object(benchmark, "EXERCISES", {name: EXERCISES[name] for name in ("pages", "median-reject", "median-approve")}):
            self.ask("POST", "/api/folders/0/comparison", {})
            self.assertTrue(reached.wait(10))
            path = f"/api/folders/0/projects/{comparison()['id']}"
            self.assertTrue(comparison()["running"])
            self.ask("POST", path + "/pause", {})
            go_on.set()
            found = self.until(lambda: not (now := comparison())["running"] and now)
            self.assertLess(sum(item["solved"] is not None for item in found["routes"][0]["exercises"]), 3)
            self.ask("POST", path + "/run", {})
            found = self.until(lambda: not (now := comparison())["running"] and now)
        self.assertEqual((found["error"], found["routes"][0]["code"]["solved"], found["routes"][0]["review"]["solved"]), (None, 1, 2))
        self.assertAlmostEqual(found["started"], time.time(), delta=30)
        self.assertEqual(self.ask("GET", "/api/folders/0/projects")["projects"], [])


if __name__ == "__main__":
    unittest.main()
