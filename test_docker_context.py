from pathlib import Path
import unittest


class DockerContextTest(unittest.TestCase):
    def test_copy_sources_in_allowlist(self):
        root = Path(__file__).resolve().parent
        rules = (root / '.dockerignore').read_text().splitlines()
        self.assertEqual(rules[0], '**')
        for line in (root / 'Dockerfile').read_text().splitlines():
            if line.startswith('COPY '):
                for source in line.split()[1:-1]:
                    with self.subTest(source=source):
                        self.assertTrue((root / source).is_file())
                        self.assertIn('!' + source, rules)
