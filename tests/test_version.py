"""应用版本和分层镜像发布合同。"""
from pathlib import Path
import re
from types import SimpleNamespace
import tempfile
import unittest

from scripts.build_images import connection_arguments
from scripts.bump_version import next_version
from webapp.version import VERSION, read_version


ROOT = Path(__file__).resolve().parents[1]


class VersionTests(unittest.TestCase):
    def test_single_version_file_is_the_application_source(self):
        self.assertEqual(read_version(), VERSION)

    def test_version_is_strict_semver(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'VERSION'
            for invalid in ('1.2', 'v1.2.3', '1.2.3-dev', '01.2.3'):
                path.write_text(invalid, encoding='utf-8')
                with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                    read_version(path)

    def test_bump_never_moves_backwards_or_reuses_a_version(self):
        self.assertEqual(next_version('1.2.3', 'patch'), '1.2.4')
        self.assertEqual(next_version('1.2.3', 'minor'), '1.3.0')
        self.assertEqual(next_version('1.2.3', 'major'), '2.0.0')
        self.assertEqual(next_version('1.2.3', '1.4.0'), '1.4.0')
        for target in ('1.2.3', '1.2.2', '1.1.9'):
            with self.subTest(target=target), self.assertRaises(ValueError):
                next_version('1.2.3', target)

    def test_application_image_contains_only_release_layers(self):
        application = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
        runtime = (ROOT / 'docker/Dockerfile.runtime').read_text(encoding='utf-8')
        runtime_image = (ROOT / 'docker/runtime-image.txt').read_text(encoding='utf-8').strip()
        self.assertIn('FROM ${FRAMEFLOW_RUNTIME_IMAGE} AS application', application)
        self.assertEqual(re.search(r'ARG FRAMEFLOW_RUNTIME_IMAGE=(\S+)', application)[1], runtime_image)
        self.assertNotIn('apt-get', application)
        self.assertNotIn('pip install', application)
        self.assertIn('apt-get', runtime)
        self.assertIn('pip install', runtime)
        self.assertIn('COPY VERSION ./VERSION', application)

    def test_build_proxy_is_explicit_and_does_not_enter_the_image_definition(self):
        options = SimpleNamespace(network='host', http_proxy='http://127.0.0.1:7890',
                                  https_proxy='http://127.0.0.1:7890')
        self.assertEqual(connection_arguments(options), [
            '--network', 'host', '--build-arg', 'HTTP_PROXY=http://127.0.0.1:7890',
            '--build-arg', 'HTTPS_PROXY=http://127.0.0.1:7890'])


if __name__ == '__main__':
    unittest.main()
