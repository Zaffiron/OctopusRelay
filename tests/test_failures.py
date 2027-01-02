import unittest

from relaymind.failures import describe

SAMPLE = """
.......F.........
======================================================================
FAIL: test_subprocess_graphics_play (test_graphics_dungeon.TestGraphicsDungeon.test_subprocess_graphics_play)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "/work/test_graphics_dungeon.py", line 167, in test_subprocess_graphics_play
    self.assertEqual(proc.returncode, 0, proc.stderr)
    ~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
AssertionError: 1 != 0 : Traceback (most recent call last):
  File "/work/graphics_play.py", line 7, in <module>
    graphics_dungeon.main()
    ~~~~~~~~~~~~~~~~~~~~~^^
  File "/work/graphics_dungeon.py", line 326, in main
    if seed is not None or not _read_play_again_line():
                               ~~~~~~~~~~~~~~~~~~~~~^^
  File "/work/wasd_dungeon.py", line 221, in _read_play_again_line
    return input("> ")
           ~~~~~~~~~^^^
EOFError: EOF when reading a line


----------------------------------------------------------------------
Ran 53 tests in 4.773s

FAILED (failures=1)
"""

ASSERTION = """
======================================================================
FAIL: test_double (test_calc.TestCalc.test_double)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "/work/test_calc.py", line 12, in test_double
    self.assertEqual(double(2), 4)
AssertionError: 3 != 4

----------------------------------------------------------------------
Ran 1 test in 0.001s

FAILED (failures=1)
"""


class FailureExplanationTests(unittest.TestCase):
    def test_explains_eof_and_writes_a_repair_hint(self):
        result = describe({"status": "CHECK_FAILED", "result": "failed", "output": SAMPLE})
        explanation, hint = result["explanation"], result["hint"]
        self.assertIn("TestGraphicsDungeon.test_subprocess_graphics_play failed", explanation)
        self.assertIn("expected 0 but got 1", explanation)
        self.assertIn("input line", explanation)
        self.assertIn("EOFError", explanation)
        self.assertIn("wasd_dungeon.py:221", explanation)
        self.assertIn("EOF", hint)
        self.assertIn("exit cleanly", hint)
        self.assertIn("wasd_dungeon.py:221", hint)
        self.assertLessEqual(len(hint.encode()), 1800)

    def test_explains_an_assertion_with_expected_and_actual(self):
        result = describe({"status": "CHECK_FAILED", "result": "failed", "output": ASSERTION})
        self.assertIn("TestCalc.test_double failed: expected 4 but got 3", result["explanation"])
        self.assertIn("test_calc.py:12", result["explanation"])
        self.assertIn("expected 4 but got 3", result["hint"])

    def test_explains_review_invalid_change_timeout_and_memory(self):
        review = describe({"status": "REVIEW_REJECTED", "result": "passed", "output": "",
                           "review": {"verdict": "reject", "summary": "Bad edge case",
                                      "problems": [{"path": "calc.py", "problem": "double(None) crashes"}]}})
        self.assertIn("Bad edge case", review["explanation"])
        self.assertIn("calc.py: double(None) crashes", review["explanation"])
        self.assertIn("calc.py: double(None) crashes", review["hint"])
        invalid = describe({"status": "INVALID_CHANGE", "result": "answer_not_json", "output": ""})
        self.assertIn("answer not json", invalid["explanation"])
        self.assertIn("JSON", invalid["hint"])
        for result, word in (("timeout", "timed out"), ("memory", "too much memory")):
            explained = describe({"status": "CHECK_FAILED", "result": result, "output": ""})
            self.assertIn(word, explained["explanation"])
            self.assertIn(word, explained["hint"])

    def test_explains_pytest_node_compiler_and_python_traceback_failures(self):
        pytest_output = """
=========================== FAILURES ===========================
_____________________________ test_double ______________________________
    def test_double():
>       assert double(2) == 4
E       assert 3 == 4
E        +  where 3 = double(2)

test_calc.py:5: AssertionError
=========================== short test summary info ============================
FAILED test_calc.py::test_double - assert 3 == 4
1 failed in 0.12s
"""
        tested = describe({"status": "CHECK_FAILED", "result": "failed", "output": pytest_output})
        self.assertIn("Test test_double failed: expected 4 but got 3", tested["explanation"])
        self.assertIn("test_calc.py:5", tested["explanation"])
        self.assertIn("expected 4 but got 3", tested["hint"])
        node_output = """
✖ double (1.2ms)
  AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:

  3 !== 4

      at Context.<anonymous> (test/calc.test.js:12:15)
"""
        node = describe({"status": "CHECK_FAILED", "result": "failed", "output": node_output})
        self.assertIn("Test double failed: expected 4 but got 3", node["explanation"])
        self.assertIn("calc.test.js:12", node["explanation"])
        compiler = describe({"status": "CHECK_FAILED", "result": "failed",
                             "output": "src/main.c:12:5: error: 'x' undeclared (first use in this function)\n"})
        self.assertIn("main.c:12:5", compiler["explanation"])
        self.assertIn("'x' undeclared", compiler["explanation"])
        self.assertIn("main.c:12:5", compiler["hint"])
        for kind, message, hint in (
                ("ModuleNotFoundError", "No module named 'missing'", "missing module or import"),
                ("SyntaxError", "invalid syntax", "syntax error")):
            trace = ('Traceback (most recent call last):\n  File "app.py", line 2\n    import missing\n'
                     f'{kind}: {message}\n')
            result = describe({"status": "CHECK_FAILED", "result": "failed", "output": trace})
            self.assertIn(kind, result["explanation"])
            self.assertIn(hint, result["hint"])

    def test_explains_turned_down_plan_review_and_goal_answers(self):
        plan = describe({"status": "INVALID_PROPOSAL", "result": None, "reason": "proposal_wrong_fields"})
        self.assertIn("plan answer did not have the required fields", plan["explanation"])
        self.assertIn("plan_version", plan["hint"])
        review = describe({"status": "INVALID_REVIEW", "result": None, "reason": "review_contradicts_itself"})
        self.assertIn("contradicted", review["explanation"])
        self.assertIn("problems list", review["hint"])
        goal = describe({"status": "INVALID_CHECK", "result": None, "reason": "answer_not_json"})
        self.assertIn("not one complete JSON object", goal["explanation"])
        self.assertIn("JSON object", goal["hint"])

    def test_output_is_secret_filtered_and_generic_failures_still_say_something(self):
        output = ("password = 'abcdefgh12345'\n" + "AssertionError: 3 != 4\n")
        result = describe({"status": "CHECK_FAILED", "result": "failed", "output": output})
        self.assertNotIn("abcdefgh12345", result["explanation"] + result["hint"])
        generic = describe({"status": "CHECK_FAILED", "result": "failed", "output": "Syntax error near line 4\n"})
        self.assertIn("Last output", generic["explanation"])
        self.assertIn("Syntax error", generic["hint"])
        no_tests = describe({"status": "CHECK_FAILED", "result": "failed", "output": "NO TESTS RAN\n"})
        self.assertIn("ran no tests", no_tests["explanation"])
        self.assertIn("Add a test", no_tests["hint"])


if __name__ == "__main__":
    unittest.main()
