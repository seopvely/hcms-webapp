# backend/app/services/provision_crypto.py
"""온보딩 비밀값 암호화 (설계서 §7-4) — 직원이 입력한 비밀번호를 받자마자 러너 공개키로 암호화한다.

형식(러너와 같은 규약): 무작위 32바이트 키로 AES-256-GCM, 키는 RSA-OAEP(SHA-256, MGF1-SHA256)로 감싼다.
secret_blob = base64(JSON {"v":1, "k":b64(감싼 키), "n":b64(12바이트 nonce), "c":b64(암호문+태그)})
평문은 이 모듈 밖으로 나가지 않는다 — 로그·예외 메시지에도 넣지 않는다.
"""
import base64
import json
import os

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# 직원 요청의 키 → addsite 비밀 파일(~/script/run/<run_id>/secrets) 키
SECRET_KEY_MAP = {
    "ext_login_pass": "APP_LOGIN_PASS",
    "ext_sudo_pass": "APP_SUDO_PASS",
    "ext_db_pass": "EXT_DB_PASS",
    "src_login_pass": "SRC_LOGIN_PASS",
    "src_sudo_pass": "SRC_SUDO_PASS",
    "src_db_pass": "SRC_DB_PASS",
}

_pubkey_cache: dict[str, tuple[float, rsa.RSAPublicKey]] = {}


class PubkeyUnavailable(Exception):
    """공개키 파일이 없거나 형식이 틀림(경로·값은 메시지에 넣지 않는다)."""


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def load_pubkey(path: str) -> rsa.RSAPublicKey:
    if not path:
        raise PubkeyUnavailable()
    try:
        mtime = os.stat(path).st_mtime
        cached = _pubkey_cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
        with open(path, "rb") as f:
            key = serialization.load_pem_public_key(f.read())
    except (OSError, ValueError, TypeError):
        raise PubkeyUnavailable() from None
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 2048:
        raise PubkeyUnavailable()
    _pubkey_cache[path] = (mtime, key)
    return key


def map_secrets(secrets: dict[str, str | None]) -> dict[str, str]:
    """요청 키를 비밀 파일 키로 바꾼다. 빈 값은 뺀다."""
    return {SECRET_KEY_MAP[k]: v for k, v in secrets.items() if k in SECRET_KEY_MAP and v}


def encrypt_secrets(mapped: dict[str, str], pubkey_path: str) -> str:
    key = load_pubkey(pubkey_path)
    data_key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    plaintext = json.dumps(mapped, ensure_ascii=False).encode("utf-8")
    ciphertext = AESGCM(data_key).encrypt(nonce, plaintext, None)
    wrapped = key.encrypt(
        data_key,
        padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
    )
    envelope = {"v": 1, "k": _b64(wrapped), "n": _b64(nonce), "c": _b64(ciphertext)}
    return _b64(json.dumps(envelope, separators=(",", ":")).encode("ascii"))
