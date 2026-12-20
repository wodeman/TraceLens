"""Run independently with python -m unittest discover -s scripts."""

import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from check_release_version import check_version


class ReleaseVersionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for path, text in {
            "sdk/python/pyproject.toml": '[project]\nversion = "1.2.3"\n',
            "server/pyproject.toml": '[project]\nversion = "1.2.3"\n',
            "sdk/python/agent_tracedown/tracer.py": 'SDK_VERSION = "1.2.3"\n',
            "server/tracedown_server/__init__.py": '__version__ = "1.2.3"\n',
            "sdk/typescript/package.json": '{"version":"1.2.3"}',
            "sdk/typescript/package-lock.json": '{"version":"1.2.3","packages":{"":{"version":"1.2.3"}}}',
            "sdk/typescript/src/version.ts": 'export const SDK_VERSION = "1.2.3";\n',
        }.items():
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")

    def test_only_the_exact_tag_matches(self):
        check_version("v1.2.3", self.root)
        for tag in ("1.2.3", "v", "v1.2", "v1.2.30", "v1.2.*", "v1[.]2[.]3"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                check_version(tag, self.root)

    def test_each_version_must_match_even_if_another_field_matches(self):
        for file in self.root.rglob("*"):
            if not file.is_file():
                continue
            original = file.read_text(encoding="utf-8")
            for match in re.finditer(r"1\.2\.3", original):
                with self.subTest(path=file.relative_to(self.root), offset=match.start()):
                    changed = original[:match.start()] + "1x2x3" + original[match.end():]
                    file.write_text(changed, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "Version mismatch"):
                        check_version("v1.2.3", self.root)
                file.write_text(original, encoding="utf-8")
