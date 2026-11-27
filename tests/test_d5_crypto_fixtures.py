"""Exercise D5 with real ECDSA; only the production public point is replaced."""
import hashlib
import importlib.util
from pathlib import Path
import unittest
from unittest import mock

from tools import build_selector_ipcc as builder
from tools import install_prepared_pair as installer

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'd5'
SELECTOR = 'test-selector.bundle'


def manifest(filename):
    payload = (FIXTURES / filename).read_bytes()
    return {'selector_sha256': hashlib.sha256(SELECTOR.encode()).hexdigest(),
            'packages': [{'role': 'forward', 'file': filename,
                          'bundle_identifier': 'com.apple.testfixture', 'bundle_version': '1.0',
                          'sha256': hashlib.sha256(payload).hexdigest()}]}


@unittest.skipUnless(importlib.util.find_spec('cryptography'), 'cryptography is not installed')
class TestSignatureFixtures(unittest.TestCase):
    def test_valid_ipcc_signature_accepted(self):
        with mock.patch.object(builder, 'APPLE_PRODUCTION_P384', (FIXTURES / 'test-public-point.bin').read_bytes()):
            self.assertEqual(installer.inspect_package(FIXTURES, 'forward', manifest('valid.ipcc')),
                             (FIXTURES / 'valid.ipcc').read_bytes())

    def test_tampered_ipcc_signature_rejected(self):
        # The manifest digest is recomputed for the modified archive so rejection
        # must come from ECDSA verification rather than the outer hash gate.
        with mock.patch.object(builder, 'APPLE_PRODUCTION_P384', (FIXTURES / 'test-public-point.bin').read_bytes()):
            with self.assertRaisesRegex(builder.BuildError, 'invalid Apple signature group'):
                installer.inspect_package(FIXTURES, 'forward', manifest('tampered.ipcc'))

    def test_fixture_not_accepted_with_production_key(self):
        with self.assertRaisesRegex(builder.BuildError, 'invalid Apple signature group'):
            installer.inspect_package(FIXTURES, 'forward', manifest('valid.ipcc'))
