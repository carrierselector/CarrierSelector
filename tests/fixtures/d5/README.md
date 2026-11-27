# D5 test-only ECDSA fixtures

These files contain synthetic data and a fresh disposable P-384 test key, not an Apple key or certificate. `valid.ipcc` has an ECDSA/SHA-384 signature in the `CBSignature3` plist field; `tampered.ipcc` changes a signed carrier plist while preserving the signature. The test recomputes each outer archive digest, so the tampered case must fail cryptographic verification rather than the outer digest check.

The program's actual verification uses raw DER ECDSA signatures, not CMS. `test-certificate.pem` is a self-signed test certificate supplied for inspection only; it is not used by the production verifier or by the tests. Tests substitute `test-public-point.bin` for the production public point only within a context manager. Another test ensures the fixture is rejected by the unmodified production key. Nothing changes production trust configuration.

Regenerate using Python 3.12+ and OpenSSL:

```sh
python tests/fixtures/d5/generate.py
```

The generator creates a random ephemeral P-384 key in a temporary directory, generates a self-signed certificate and public point, creates canonical XML plists, hashes the sorted common-file bytes followed by each length-prefixed basename as in the implementation, and signs using OpenSSL ECDSA/SHA-384. The private key is discarded automatically. Regeneration changes the key, certificate, signature, and fixture hashes. The fixtures are test-only and must never be installed on a device.
