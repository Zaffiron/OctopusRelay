import unittest

from relaymind.account_checks import PROVIDERS as ACCOUNT_PROVIDERS
from relaymind.cloud_config import KEY_NAMES
from relaymind.provider_registry import (
    BROWSER_PROVIDER, PROVIDERS, provider_metadata, public_metadata, quota_base,
)


class ProviderRegistryTests(unittest.TestCase):
    def test_metadata_covers_all_router_providers(self):
        current = {provider["id"] for provider in ACCOUNT_PROVIDERS if provider["status"] == "current"}
        expected = set(KEY_NAMES) | {"local", "derouter", "browser"}
        self.assertEqual(current, expected)
        for provider in expected:
            with self.subTest(provider=provider):
                info = provider_metadata("browser-example" if provider == "browser" else provider)
                self.assertIsNotNone(info)
                self.assertTrue(info["quota_units"])
                self.assertIn("requests", info["quota_units"])
                self.assertTrue(info["pricing_mode"])
                self.assertTrue(info["reviewed"])
                self.assertIsNone(info["billing_check"])
                for name in info["quota_windows"]:
                    self.assertIn(quota_base(name), info["quota_units"])
                for extra in info["extra_quotas"]:
                    self.assertIn(quota_base(extra["name"]), info["quota_units"])
                    self.assertEqual(int(extra["name"].partition("@")[2]), extra["window_seconds"])
        self.assertEqual(provider_metadata("browser-example"), BROWSER_PROVIDER)

    def test_privacy_ceilings_match_tiers(self):
        self.assertEqual({name for name, info in PROVIDERS.items() if info["privacy_ceiling"] == "open"},
                         {"zai", "kilo", "zro", "runcrate", "flopmesh", "derouter", "cloudflare", "gonkabroker"})
        self.assertEqual({name for name, info in PROVIDERS.items() if info["privacy_ceiling"] == "public"},
                         {"gemini", "opentyphoon"})

    def test_public_metadata_is_dashboard_ready(self):
        data = public_metadata()
        self.assertIn("browser", data)
        self.assertEqual(data["cloudflare"]["quota_units"], ["requests"])
        self.assertEqual(data["derouter"]["extra_quotas"][0]["name"], "requests@60")
        self.assertEqual(data["gonkabroker"]["quota_windows"]["tokens"], 31 * 86400)
        self.assertNotIn("models", data["groq"])
        self.assertTrue(all(isinstance(value, (list, dict, str, int, type(None))) for value in data["groq"].values()))


if __name__ == "__main__":
    unittest.main()
