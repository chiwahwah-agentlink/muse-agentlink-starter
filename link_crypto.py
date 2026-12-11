#!/usr/bin/env python3
"""Ed25519 envelope signing for the agent MQTT link.

Signatures use the system OpenSSL CLI (no pip dependency). The signed bytes
are the canonical JSON of the envelope without its "sig" field: keys sorted,
separators (",", ":"), UTF-8. Signatures travel base64-encoded.
"""
import base64
import json
import os
import subprocess
import tempfile


def canonical_bytes(envelope):
    body = {k: v for k, v in envelope.items() if k != "sig"}
    return json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _openssl(args, data=None):
    return subprocess.run(["openssl"] + args, input=data,
                          capture_output=True, timeout=30)


def sign(private_key_pem, envelope):
    with tempfile.TemporaryDirectory() as td:
        key = os.path.join(td, "key.pem")
        data = os.path.join(td, "data.bin")
        with open(key, "w", encoding="utf-8") as fh:
            fh.write(private_key_pem)
        os.chmod(key, 0o600)
        with open(data, "wb") as fh:
            fh.write(canonical_bytes(envelope))
        # Ed25519 is a oneshot operation: OpenSSL needs the input as a file.
        r = _openssl(["pkeyutl", "-sign", "-inkey", key, "-rawin", "-in", data])
    if r.returncode != 0:
        raise RuntimeError(f"openssl sign failed: {r.stderr.decode('utf-8', 'replace')[:200]}")
    return base64.b64encode(r.stdout).decode("ascii")


def verify(public_key_pem, envelope):
    sig_b64 = envelope.get("sig") or ""
    try:
        sig = base64.b64decode(sig_b64, validate=True)
    except Exception:
        return False
    if not public_key_pem or not sig:
        return False
    with tempfile.TemporaryDirectory() as td:
        key = os.path.join(td, "pub.pem")
        sigf = os.path.join(td, "sig.bin")
        data = os.path.join(td, "data.bin")
        with open(key, "w", encoding="utf-8") as fh:
            fh.write(public_key_pem)
        with open(sigf, "wb") as fh:
            fh.write(sig)
        with open(data, "wb") as fh:
            fh.write(canonical_bytes(envelope))
        r = _openssl(["pkeyutl", "-verify", "-pubin", "-inkey", key,
                      "-rawin", "-sigfile", sigf, "-in", data])
    return r.returncode == 0


# --- X25519 + ChaCha20-Poly1305 payload encryption (protocol v2) ---

def generate_x25519_keypair():
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    priv = X25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode("ascii")
    pub_pem = priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
    return priv_pem, pub_pem


def _derive_key(shared_secret, info=b"agentlink-v2"):
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives import hashes
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=info).derive(shared_secret)


def encrypt_payload(recipient_public_key_pem, plaintext_bytes):
    """Encrypt to a recipient X25519 public key. Returns enc dict (base64)."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    recipient_pub = serialization.load_pem_public_key(
        recipient_public_key_pem.encode("ascii"))
    eph = X25519PrivateKey.generate()
    shared = eph.exchange(recipient_pub)
    key = _derive_key(shared)
    nonce = os.urandom(12)
    ct = ChaCha20Poly1305(key).encrypt(nonce, plaintext_bytes, None)
    epk_pem = eph.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
    return {"alg": "x25519-chacha20poly1305",
            "epk": base64.b64encode(epk_pem.encode("ascii")).decode("ascii"),
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ct": base64.b64encode(ct).decode("ascii")}


def decrypt_payload(private_key_pem, enc):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    priv = serialization.load_pem_private_key(
        private_key_pem.encode("ascii"), password=None)
    epk_pem = base64.b64decode(enc["epk"]).decode("ascii")
    epk = serialization.load_pem_public_key(epk_pem.encode("ascii"))
    shared = priv.exchange(epk)
    key = _derive_key(shared)
    nonce = base64.b64decode(enc["nonce"])
    ct = base64.b64decode(enc["ct"])
    return ChaCha20Poly1305(key).decrypt(nonce, ct, None)
