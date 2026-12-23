import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from gateway.config import load_config


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "routes.json"
        fixture = Path(__file__).resolve().parents[1] / "config" / "routes.local.json"
        self.config = json.loads(fixture.read_text(encoding="utf-8-sig"))

    def read(self):
        self.path.write_text(json.dumps(self.config), encoding="utf-8")
        return load_config(self.path)

    def test_adding_service_requires_only_configuration(self):
        route = dict(self.config["routes"][0], name="billing", prefix="/api/billing",
                     upstreams=["http://billing:8080"], methods=["GET", "POST"])
        self.config["routes"].append(route)
        actual = asdict(self.read().routes[-1])
        self.assertEqual(actual["upstreams"], ("http://billing:8080",))
        self.assertEqual(actual["methods"], ("GET", "POST"))
        self.assertEqual(actual["name"], "billing")

    def test_invalid_policy_rejected_before_serving(self):
        original = self.config["routes"][0]
        for field, value in [("algorithm", "random"), ("cache_ttl", -1), ("timeout", 0),
                             ("health_path", "health"), ("upstreams", []),
                             ("upstreams", ["http://service:80/api"]), ("prefix", "/gateway/config")]:
            with self.subTest(field=field, value=value):
                self.config["routes"][0] = dict(original, **{field: value})
                with self.assertRaises(ValueError):
                    self.read()

    def test_duplicate_route_prefix_rejected(self):
        self.config["routes"].append(dict(self.config["routes"][0], name="alias"))
        with self.assertRaises(ValueError):
            self.read()
