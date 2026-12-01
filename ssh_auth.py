"""Parse uploaded SSH keys and distinguish them from legacy saved passwords."""

from io import StringIO

import paramiko
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

KEY_PREFIX = b"\xffSSH1:"
MAX_KEY_SIZE = 64 * 1024


def load_key(data, passphrase=None):
    if data.lstrip().startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----"):
        key = serialization.load_ssh_private_key(data.strip() + b"\n", passphrase)
    else:
        key = serialization.load_pem_private_key(data, passphrase)

    if isinstance(key, rsa.RSAPrivateKey):
        reader = paramiko.RSAKey
    elif isinstance(key, ec.EllipticCurvePrivateKey):
        reader = paramiko.ECDSAKey
    elif isinstance(key, ed25519.Ed25519PrivateKey):
        reader = paramiko.Ed25519Key
    else:
        raise ValueError("Unsupported SSH key type")
    normalized = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption(),
    )
    return reader.from_private_key(StringIO(normalized.decode("ascii"))), normalized


def decode(secret):
    if secret is None:
        return None, None
    if secret.startswith(KEY_PREFIX):
        key, _ = load_key(secret[len(KEY_PREFIX):])
        return None, key
    return secret.decode(), None
