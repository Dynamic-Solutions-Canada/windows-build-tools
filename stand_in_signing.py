"""Sign packages built in a VM without the private dev signing key ever entering the VM.

The packaging scripts take a certificate, because a dev package's publisher must equal the subject of
the certificate that signs it. So each VM build gets a stand-in: a new self-signed key with the real
key's subject, valid for two days and used for that one build. The package comes back with the right
identity and a worthless signature, which resign() replaces with the real one on this machine, using
osslsigncode. Nothing trusts the stand-in, so a package that skipped resign() cannot be installed.
"""
import json
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile

PACKAGE_SUFFIXES = ('.msix', '.msixbundle')
_TOOLS = ('openssl', 'osslsigncode')


def require_tools():
    """Raise FileNotFoundError before any build work when a signing tool is missing."""
    missing = [tool for tool in _TOOLS if shutil.which(tool) is None]
    if missing:
        raise FileNotFoundError(f'Signing a VM build needs {" and ".join(missing)} on this machine '
                                '(Ubuntu: sudo apt install openssl osslsigncode)')


def _openssl(*arguments, **kwargs):
    """Run openssl and return its output bytes; a failure reports openssl's own message."""
    result = subprocess.run(['openssl', *map(str, arguments)], capture_output=True, **kwargs)
    if result.returncode != 0:
        raise RuntimeError(f'openssl {arguments[0]} failed: {result.stderr.decode(errors="replace").strip()}')
    return result.stdout


def public_certificate(pfx, password_file):
    """Return the PFX's own certificate as DER bytes. The private key is not read out."""
    pem = _openssl('pkcs12', '-in', pfx, '-passin', f'file:{password_file}', '-nokeys', '-clcerts')
    return _openssl('x509', '-outform', 'DER', input=pem)


def _common_name(certificate):
    """Return the subject's CN. The dev keys use a bare CN, so anything longer is refused, not guessed."""
    subject = _openssl('x509', '-inform', 'DER', '-noout', '-subject', '-nameopt', 'RFC2253', input=certificate)
    match = re.fullmatch(r'subject=CN=([A-Za-z0-9 .-]+)', subject.decode().strip())
    if not match:
        raise RuntimeError('The dev signing certificate subject must be a single plain CN')
    return match.group(1)


def create_stand_in(certificate, target):
    """Write a throwaway PFX with the subject of `certificate` (DER bytes) to `target`; return its password."""
    password = secrets.token_hex(16)
    with tempfile.TemporaryDirectory(prefix='stand-in-') as directory:
        key, cert = Path(directory) / 'key.pem', Path(directory) / 'cert.pem'
        _openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', key, '-out', cert, '-days', '2',
                 '-subj', f'/CN={_common_name(certificate)}',
                 '-addext', 'keyUsage=digitalSignature', '-addext', 'extendedKeyUsage=codeSigning')
        target.parent.mkdir(parents=True, exist_ok=True)
        _openssl('pkcs12', '-export', '-inkey', key, '-in', cert, '-out', target, '-passout', f'pass:{password}')
    return password


def skip_embedded_signing(staged_source):
    """Turn off sign_embedded_executables in the staged manifest only.

    A signature inside the package cannot be replaced afterwards, so with a stand-in the executables
    stay unsigned rather than carrying an untrusted signature. The package's own signature covers them.
    """
    manifest = Path(staged_source) / 'windows-build.json'
    if not manifest.is_file():
        return
    config = json.loads(manifest.read_text())
    if config.get('sign_embedded_executables'):
        config['sign_embedded_executables'] = False
        manifest.write_text(json.dumps(config, indent=2))
        print('Executables inside this package stay unsigned (VM build); the package itself is signed.', flush=True)


def packages_under(*folders):
    """Every MSIX or bundle below the given folders; a folder that does not exist has none."""
    return sorted(path for folder in folders if Path(folder).is_dir()
                  for path in Path(folder).rglob('*') if path.suffix in PACKAGE_SUFFIXES)


def _signer(package):
    """Return the DER certificate that signed the package, from the signature osslsigncode extracts."""
    with tempfile.TemporaryDirectory(prefix='signature-') as directory:
        signature = Path(directory) / 'signature.pem'
        _osslsigncode('extract-signature', '-pem', '-in', package, '-out', signature)
        pem = _openssl('pkcs7', '-in', signature, '-print_certs')
    # A self-signed key's signature carries one certificate, so the first is the signer.
    return _openssl('x509', '-outform', 'DER', input=pem)


def _osslsigncode(*arguments):
    """Run osslsigncode; its password only ever comes from a file, never the command line."""
    result = subprocess.run(['osslsigncode', *map(str, arguments)], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f'osslsigncode {arguments[0]} failed: {(result.stdout + result.stderr).strip()}')


def resign(package, pfx, password_file, certificate):
    """Replace the package's signature with one from the real key, and confirm who signed the result.

    The signed copy replaces the original only after its signer matches `certificate`, so a failure
    never leaves a half-signed package under the package's name.
    """
    package = Path(package)
    signed = package.with_name(package.name + '.signing')
    signed.unlink(missing_ok=True)
    try:
        _osslsigncode('sign', '-pkcs12', pfx, '-readpass', password_file, '-in', package, '-out', signed)
        if _signer(signed) != certificate:
            raise RuntimeError(f'{package.name} was not signed by the expected key')
        signed.replace(package)
    finally:
        signed.unlink(missing_ok=True)
