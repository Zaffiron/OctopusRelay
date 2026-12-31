import json
import subprocess
import sys
import unittest
from pathlib import Path

from relaymind.account_checks import (
    METHODS, PROVIDER_BY_ID, PROVIDERS, markdown, method_groups, payload, render_methods, selected, stats,
)
from relaymind.cloud_config import KEY_NAMES

ROOT = Path(__file__).resolve().parents[1]


class AccountCheckTests(unittest.TestCase):
    def test_current_providers_cover_the_router(self):
        current = {provider["id"] for provider in PROVIDERS if provider["status"] == "current"}
        self.assertEqual(current, set(KEY_NAMES) | {"local", "browser"})
        proposed = {provider["id"] for provider in PROVIDERS if provider["status"].startswith("proposed")}
        self.assertEqual(proposed, {
            "dlnew", "cloudflare", "orcarouter", "opentyphoon", "runcrate", "flopmesh", "derouter",
            "axforge", "aionlabs", "gonkabroker", "tryflama",
        })

    def test_every_provider_has_sources_methods_checks_and_sharing_notes(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider["id"]):
                for field in ("id", "name", "status", "tier", "account", "methods", "checks", "shared_machine",
                              "sources", "reviewed"):
                    self.assertTrue(provider[field], field)
                self.assertTrue(set(provider["methods"]) <= set(METHODS))
                self.assertTrue(provider["checks"])
                self.assertTrue(provider["sources"])

    def test_method_groups_are_complete(self):
        groups = dict(method_groups(selected()))
        self.assertIn("gonkabroker", groups["Phone number or SMS verification"])
        self.assertIn("munito", groups["Phone number or SMS verification"])
        self.assertIn("axforge", groups["Card verification or card-on-file check"])
        self.assertIn("vaaya", groups["GitHub sign-in or GitHub account age"])
        self.assertIn("derouter", groups["IP address (anonymous/keyless limit)"])
        listed = {provider_id for ids in groups.values() for provider_id in ids}
        self.assertEqual(listed, set(PROVIDER_BY_ID))
        self.assertIn("Providers may also use undisclosed fraud", render_methods(selected()))

    def test_stats_and_payload_are_ready_for_the_app(self):
        summary = stats()
        self.assertEqual(summary["total"], len(PROVIDERS))
        self.assertEqual(summary["current"] + summary["proposed"], summary["total"])
        methods = {method["key"]: method for method in summary["methods"]}
        self.assertEqual(methods["phone"]["count"], 3)
        self.assertEqual(methods["phone"]["providers"], ["munito", "gemini", "gonkabroker"])
        data = payload()
        self.assertEqual(data["stats"], summary)
        self.assertEqual(len(data["advice"]), 5)
        self.assertEqual(len(data["providers"]), len(PROVIDERS))

    def test_provider_selection_and_unknown_provider(self):
        self.assertEqual([provider["id"] for provider in selected("current")], [
            "groq", "openrouter", "requesty", "vaaya", "munito", "gemini", "zai", "kilo", "zro", "local", "browser"])
        self.assertEqual([provider["id"] for provider in selected(provider_id="munito")], ["munito"])
        with self.assertRaisesRegex(ValueError, "Unknown provider"):
            selected(provider_id="does-not-exist")

    def test_cli_json_provider_methods_and_markdown(self):
        run = lambda *args: subprocess.run(
            [sys.executable, "-m", "relaymind.account_checks", *args],
            cwd=ROOT, check=True, capture_output=True, text=True,
        )
        data = json.loads(run("--json", "--current").stdout)
        self.assertEqual(len(data["providers"]), 11)
        self.assertIn("advice", data)
        self.assertIn("Account:", run("--provider", "munito").stdout)
        self.assertIn("gonkabroker", run("--methods", "--proposed").stdout)
        with self.assertRaises(subprocess.CalledProcessError):
            run("--provider", "does-not-exist")
        with self.assertRaises(subprocess.CalledProcessError):
            run("--methods", "--provider", "munito")

    def test_generated_reference_matches_module(self):
        path = ROOT / "docs" / "provider-account-checks.md"
        self.assertEqual(path.read_text(encoding="utf-8").replace("\r\n", "\n"), markdown())


if __name__ == "__main__":
    unittest.main()
