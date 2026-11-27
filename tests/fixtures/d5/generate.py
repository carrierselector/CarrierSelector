"""Regenerate disposable test-only P-384 fixtures; requires OpenSSL."""
import hashlib
import plistlib
from pathlib import Path
import struct
import subprocess
import tempfile
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = 'Payload/test-selector.bundle/'


def run(*args):
    subprocess.run(['openssl', *map(str, args)], check=True, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)


def write_package(path, files):
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(ROOT, b'')
        for name, data in sorted(files.items()):
            archive.writestr(ROOT + name, data)


def main():
    info = plistlib.dumps({'CFBundleIdentifier': 'com.apple.testfixture', 'CFBundleVersion': '1.0'},
                          fmt=plistlib.FMT_XML, sort_keys=True)
    carrier = plistlib.dumps({'Fixture': 'original'}, fmt=plistlib.FMT_XML, sort_keys=True)
    common = {'Info.plist': info, 'carrier.plist': carrier}
    material = b''.join(common[name] for name in sorted(common))
    material += b''.join(struct.pack('>I', len(name.encode())) + name.encode() for name in sorted(common))
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        key, material_file, signature, der = (root / name for name in ('key.pem', 'material', 'sig', 'public.der'))
        run('ecparam', '-name', 'secp384r1', '-genkey', '-noout', '-out', key)
        run('ec', '-in', key, '-pubout', '-outform', 'DER', '-out', der)
        run('req', '-new', '-x509', '-key', key, '-subj', '/CN=CarrierSelector Test Only/',
            '-days', '3650', '-out', HERE / 'test-certificate.pem')
        material_file.write_bytes(material)
        run('dgst', '-sha384', '-sign', key, '-out', signature, material_file)
        public = der.read_bytes()[-97:]
        if len(public) != 97 or public[0] != 4:
            raise ValueError('unexpected P-384 public point')
        (HERE / 'test-public-point.bin').write_bytes(public)
        signed = dict(common, **{'signatures/common.plist': plistlib.dumps({'CBSignature3': signature.read_bytes()})})
        write_package(HERE / 'valid.ipcc', signed)
        tampered = dict(signed, **{'carrier.plist': plistlib.dumps({'Fixture': 'modified'},
                                    fmt=plistlib.FMT_XML, sort_keys=True)})
        write_package(HERE / 'tampered.ipcc', tampered)
    for path in sorted(HERE.glob('*.ipcc')):
        print(path.name, hashlib.sha256(path.read_bytes()).hexdigest())


if __name__ == '__main__':
    main()
