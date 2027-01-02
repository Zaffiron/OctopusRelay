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
