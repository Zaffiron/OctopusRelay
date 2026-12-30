import json
import shutil
import unittest
from unittest.mock import patch

from relaymind import goal, tryout
from relaymind.repository import Repository
from tests.test_coding import RepositoryCase

GAME = """import random, sys
life, boss = {life}, 6
print("Room", random.random())
while True:
    move = input("hit, block or rest> ").split()
    if {check} and not move:
        print("hit, block or rest")
        continue
    if move[0] == "hit":
        boss -= random.randint(1, 3)
    if boss <= 0:
        print(f"After a long fight, you {{'win'}} the crown")
        break
    if move[0] != "block":
        life -= random.randint(0, 2)
    if life <= 0:
        print("You die")
        break
"""
FIGHT = """import random
MOVES = {"swings": {"attack": (4, 6, 0), "block": (3, 2, 0), "heal": (0, 6, 4)},
         "raises its shield": {"attack": (0, 3, 0), "block": (0, 2, 0), "heal": (0, 0, 5)},
         "winds up for a big hit": {"attack": (8, 3, 0), "block": (0, 5, 0), "heal": (0, 9, 4)}}
life = 30
for enemy in (12, 16, 30):
    while enemy > 0 and life > 0:
        move = random.choice(list(MOVES))
        print(f"You have {life}, it has {enemy}. It {move}.")
        while (choice := input("attack, block or heal> ")) not in MOVES[move]:
            print("attack, block or heal")
        deals, costs, heals = MOVES[move][choice]
        enemy -= deals
        if enemy > 0:
            life = min(30, life + heals) - costs
print("You win" if life > 0 else "You die")
"""
COMMAND = "python3 game.py"


def plan(**changes):
    return {"runs": [{"user": "good", "command": COMMAND, "input": "hit\nblock", "repeat": True},
                     {"user": "thoughtless", "command": COMMAND, "input": "rest", "repeat": False},
                     {"user": "mistaken", "command": COMMAND, "input": "\nfly\nhit", "repeat": True}],
            "words": ["hit", "block", "rest"], "won": "After a long fight", "reactions": [], **changes}


def games(**changes):
    return {"played": 30, "won": 10, "lost": 20, "broke": 0, "thoughtless": 5, "thoughtless_won": 0, "careful": 10, "careful_won": 0, "error": "", **changes}


class PlanTests(unittest.TestCase):
    def test_keeps_only_what_is_usable(self):
        self.assertEqual(tryout.parse_plan(json.dumps(plan()).encode()), plan())
        for output in (b"", b"no", b"[]", b"{}", b"[" * 60000, b" " * 70000, json.dumps({**plan(), "runs": 1}).encode()):
            self.assertEqual(tryout.parse_plan(output), tryout.NOTHING)
        self.assertEqual(tryout.NOTHING["runs"], [])
        run = plan()["runs"][0]
        for bad in ({"user": "root"}, {"command": ""}, {"command": "a 'b"}, {"command": "a\nb"}, {"input": "\0"}, {"input": "x" * 1001},
                    {"command": "login password=abc"}, {"input": "\ud800"}):
            with self.subTest(bad):
                self.assertEqual(tryout.parse_plan(json.dumps(plan(runs=[{**run, **bad}])).encode())["runs"], [])
        self.assertEqual(len(tryout.parse_plan(json.dumps(plan(runs=[run] * 9)).encode())["runs"]), tryout.MAX_RUNS)

    def test_what_follows_from_the_count(self):
        for easy, hard, count in ((False, False, None), (False, False, games()), (True, False, games(won=21, lost=9)),
                                  (True, False, games(thoughtless_won=3)), (True, False, games(won=5, lost=0)),
                                  (False, False, games(won=0, lost=0)), (False, True, games(won=0, lost=30)),
                                  (False, False, games(won=0, lost=30, careful_won=9)), (False, False, games(won=0, lost=30, careful=0))):
            with self.subTest(count):
                self.assertEqual((tryout.too_easy(count), tryout.too_hard(count)), (easy, hard))

    def test_the_count_outweighs_the_model(self):
        wanted = ["It is a game", goal.FAILURE + "it dies"]

        def judged(met, count):
            answer = {"seen": "s", "summary": "s", "results": [{"number": n, "evidence": "e", "met": met} for n in (2, 1)]}
            return [(item["requirement"], item["met"]) for item in goal.parse_check(json.dumps(answer).encode(), wanted, count)["requirements"]]
        self.assertEqual(judged(True, None), [(wanted[0], True), (wanted[1], True)])
        self.assertEqual(judged(True, games(won=30, lost=0)), [(wanted[0], True), (wanted[1], False)])
        self.assertEqual(judged(False, games()), [(wanted[0], False), (wanted[1], True)])
        self.assertEqual(judged(True, games(won=0, lost=30, broke=1))[2:], [(goal.HARD_TO_WIN, False), (goal.STURDY, False)])
        self.assertEqual(judged(True, games(won=0, lost=0, unclear="Victory"))[1:], [(wanted[1], True), (goal.CLEAR_END, False)])


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not installed, so trying results out is NOT tested")
class TryTests(RepositoryCase):
    def carry_out(self, asked, life=5, check=True):
        self.commit({"game.py": GAME.format(life=life, check=check)})
        repo = Repository(self.repo)
        with patch.object(tryout, "GAMES", 12):
            return tryout.carry_out(repo, repo.head("HEAD"), asked)

    def test_plays_and_counts(self):
        found = self.carry_out(plan())
        self.assertEqual([run["user"] for run in found["runs"]], ["good", "good", "thoughtless", "mistaken"])
        self.assertEqual({run["status"] for run in found["runs"]}, {"passed"})  # Also where the model forgot "repeat".
        count = found["games"]
        self.assertEqual((count["played"], count["won"] + count["lost"], count["broke"]), (12, 12, 0))
        self.assertEqual((count["thoughtless"], count["thoughtless_won"]), (tryout.THOUGHTLESS_GAMES, 0))
        [text] = tryout.as_rule(found, 4000)
        for part in ("Of 12 games with random entries", "won 0 of 5.", "The same entries as in run 1", "Entered: hit | block, and again"):
            self.assertIn(part, text)

    def test_the_recipe_for_fights_and_a_player_who_reacts(self):
        """A game made exactly by the recipe: careless players lose it, and one who reads the hints wins."""
        self.commit({"game.py": FIGHT})
        repo = Repository(self.repo)
        asked = plan(runs=[{"user": "good", "command": COMMAND, "input": "attack", "repeat": True},
                           {"user": "thoughtless", "command": COMMAND, "input": "attack", "repeat": True}],
                     words=["attack", "block", "heal"], won="You win", reactions=[["swings", "block"], ["raises", "heal"], ["winds up", "attack"]])
        with patch.object(tryout, "GAMES", 12):
            found = tryout.carry_out(repo, repo.head("HEAD"), asked)
        count = found["games"]
        self.assertEqual(count["careful"], tryout.CAREFUL_GAMES)
        self.assertGreaterEqual(count["careful_won"], 9)
        self.assertGreater(count["lost"], 9)
        self.assertFalse(tryout.too_easy(count) or tryout.too_hard(count))
        self.assertIn(f"reacts to it won {count['careful_won']} of 10", tryout.as_rule(found, 4000)[0])

    def test_easy_hard_and_broken_games(self):
        self.assertTrue(tryout.too_easy(self.carry_out(plan(), life=500)["games"]))
        self.assertTrue(tryout.too_hard(self.carry_out(plan(words=["rest"], reactions=[["block or rest", "rest"]]), life=1)["games"]))
        broken = self.carry_out(plan(), check=False)["games"]
        self.assertEqual(broken["broke"], 1)
        self.assertIn("IndexError", broken["error"])

    def test_no_count_without_a_sure_sign_of_winning(self):
        # The first is not in the code like this.
        for life, changes in enumerate(({"won": "You win"}, {"won": ""}), 5):
            self.assertIsNone(self.carry_out(plan(**changes), life)["games"])
        self.assertEqual(self.carry_out(tryout.NOTHING, 9), {"runs": [], "games": None})
        self.assertEqual(tryout.as_rule({"runs": [], "games": None}, 4000), [])

    def test_a_forgotten_part_of_the_plan_does_not_switch_the_count_off(self):
        self.commit({"game.py": """{greeting}
for left in range(9, 0, -1):
    if input("go on> ") == "q":
        break
else:
    print('You won!')
""".format(greeting="print('Hello')")})
        repo = Repository(self.repo)
        runs = [{"user": "good", "command": COMMAND, "input": "go\nq", "repeat": True}]
        with patch.object(tryout, "GAMES", 3):
            count = tryout.carry_out(repo, repo.head("HEAD"), {**tryout.NOTHING, "runs": runs, "won": "You win"})["games"]
            self.assertEqual((count["played"], count["won"]), (3, 3))
            self.commit({"game.py": "print('Fight for victory!')\ninput('You won!')\n"})
            self.assertIsNone(tryout.carry_out(repo, repo.head("HEAD"), {**tryout.NOTHING, "runs": runs})["games"])

    def test_forgotten_entries_are_added_and_repeated_ones_stay(self):
        asked = plan(runs=[], words=["attack", "attack", "block"], won="", reactions=[["door", "1"], ["swings", "block"], ["end", "quit"]])
        self.assertEqual(tryout._countable(asked, "", None)["words"], ["attack", "attack", "block", "1"])

    def test_the_careful_player_is_not_confused_by_a_menu(self):
        """The menu names all moves on every turn, after the announcement. The door takes entries that the model forgot in "words"."""
        self.commit({"game.py": FIGHT.replace("life = 30\n", "life = 30\nwhile input('door 1 or 2> ') not in ('1', '2'):\n    pass\n").replace(
            'It {move}.")', 'It {move}.\\nattack or block it when it swings, raises its shield or winds up")')})
        repo = Repository(self.repo)
        asked = plan(runs=[{"user": "good", "command": COMMAND, "input": "attack", "repeat": True}], words=["attack", "block", "heal"], won="You win",
                     reactions=[["door", "1"], ["swings", "block"], ["raises", "heal"], ["winds up", "attack"]])
        with patch.object(tryout, "GAMES", 12):
            count = tryout.carry_out(repo, repo.head("HEAD"), asked)["games"]
        self.assertGreaterEqual(count["careful_won"], 7)
        self.assertGreater(count["lost"], 9)

    def test_a_small_success_is_no_win(self):
        """"Victory" after each room says nothing about the whole game. The text that comes up once counts, if there is one."""
        rooms = "for room in range(3):\n    if input('door 1 or 2> ') == '2':\n        print('Victory in this room!')\n"
        runs = [{"user": "good", "command": COMMAND, "input": "", "repeat": True}, {"user": "thoughtless", "command": COMMAND, "input": "", "repeat": True}]
        asked = {**tryout.NOTHING, "runs": runs, "words": ["2", "1"], "won": "Victory in this room", "reactions": [["door", "2"]]}
        for end, unclear in (("", "Victory in this room"), ("if room == 2: print('You win!')\n", "")):
            self.commit({"game.py": rooms + end})
            repo = Repository(self.repo)
            with patch.object(tryout, "GAMES", 6), patch.object(tryout, "CAREFUL_GAMES", 2):
                found = tryout.carry_out(repo, repo.head("HEAD"), asked)
            count = found["games"]
            self.assertEqual((count["unclear"], count["won"], count["thoughtless_won"], count["careful"]), (unclear, 0 if unclear else 6, 0 if unclear else 5, 2))
            self.assertFalse(tryout.too_hard(count))
            self.assertEqual([run["input"] for run in found["runs"]], ["2\n1", "2\n1", "2"])  # The model gave no entries.
            [text] = tryout.as_rule(found, 6000)
            self.assertIn("door 1 or 2> [2]\nVictory in this room!", text)
            self.assertEqual("Nobody could count the wins" in text, bool(unclear))

    def test_a_tool_reads_its_input_once(self):
        self.commit({"up.py": "import sys\nprint(sys.stdin.read().upper())\n"})
        repo = Repository(self.repo)
        asked = {**tryout.NOTHING, "runs": [{"user": "good", "command": "python3 up.py", "input": "abc", "repeat": False}]}
        found = tryout.carry_out(repo, repo.head("HEAD"), asked)
        self.assertEqual([run["output"] for run in found["runs"]], ["ABC\n\n"] * 2)
        self.assertIn("Exactly the same came out", tryout.as_rule(found, 4000)[0])


if __name__ == "__main__":
    unittest.main()
