"""Official Enterprise WeChat (WeCom) callback signature verification and AES-256-CBC crypto."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from Crypto.Cipher import AES


class WeComCryptoError(ValueError):
    """Raised when WeCom signature verification or AES encryption/decryption fails."""


@dataclass
class CallbackEvent:
    to_user_name: str
    create_time: int
    msg_type: str
    event: str
    token: str
    open_kfid: str


class WeComCrypto:
    """Implements WeCom official callback encryption/decryption (AES-256-CBC + PKCS#7 32B)."""

    BLOCK_SIZE = 32

    def __init__(self, token: str, encoding_aes_key: str, corp_id: str) -> None:
        self.token = token
        self.corp_id = corp_id
        if len(encoding_aes_key) != 43:
            raise WeComCryptoError("EncodingAESKey must be 43 characters long")
        try:
            self.aes_key = base64.b64decode(encoding_aes_key + "=")
        except Exception as exc:
            raise WeComCryptoError("Invalid EncodingAESKey base64") from exc
        if len(self.aes_key) != 32:
            raise WeComCryptoError("Decoded AES key must be 32 bytes")
        self.iv = self.aes_key[:16]

    def compute_signature(self, timestamp: str, nonce: str, encrypt: str) -> str:
        items = sorted([self.token, timestamp, nonce, encrypt])
        raw = "".join(items).encode("utf-8")
        return hashlib.sha1(raw).hexdigest()

    def verify_signature(
        self, msg_signature: str, timestamp: str, nonce: str, encrypt: str
    ) -> bool:
        expected = self.compute_signature(timestamp, nonce, encrypt)
        return hmac.compare_digest(expected, msg_signature)

    def _pkcs7_pad(self, data: bytes) -> bytes:
        pad_len = self.BLOCK_SIZE - (len(data) % self.BLOCK_SIZE)
        if pad_len == 0:
            pad_len = self.BLOCK_SIZE
        return data + bytes([pad_len]) * pad_len

    def _pkcs7_unpad(self, data: bytes) -> bytes:
        if not data:
            raise WeComCryptoError("Empty decrypted payload")
        pad_len = data[-1]
        if pad_len < 1 or pad_len > self.BLOCK_SIZE or pad_len > len(data):
            raise WeComCryptoError("Invalid PKCS#7 padding length")
        if data[-pad_len:] != bytes([pad_len]) * pad_len:
            raise WeComCryptoError("Invalid PKCS#7 padding bytes")
        return data[:-pad_len]

    def decrypt(self, encrypted_b64: str) -> str:
        try:
            ciphertext = base64.b64decode(encrypted_b64)
            cipher = AES.new(self.aes_key, AES.MODE_CBC, self.iv)
            decrypted = cipher.decrypt(ciphertext)
        except Exception as exc:
            raise WeComCryptoError(f"AES decryption failed: {exc}") from exc

        unpadded = self._pkcs7_unpad(decrypted)
        if len(unpadded) < 20:
            raise WeComCryptoError("Decrypted content too short")

        msg_len = struct.unpack(">I", unpadded[16:20])[0]
        if 20 + msg_len > len(unpadded):
            raise WeComCryptoError("Invalid message length in decrypted payload")

        msg_bytes = unpadded[20 : 20 + msg_len]
        receive_id = unpadded[20 + msg_len :].decode("utf-8", errors="strict")
        if self.corp_id and receive_id != self.corp_id:
            raise WeComCryptoError(
                f"CorpID mismatch: expected {self.corp_id!r}, got {receive_id!r}"
            )
        return msg_bytes.decode("utf-8", errors="strict")

    def encrypt(self, plaintext: str) -> str:
        random_prefix = os.urandom(16)
        msg_bytes = plaintext.encode("utf-8")
        msg_len = struct.pack(">I", len(msg_bytes))
        corp_bytes = self.corp_id.encode("utf-8")
        raw = self._pkcs7_pad(random_prefix + msg_len + msg_bytes + corp_bytes)
        cipher = AES.new(self.aes_key, AES.MODE_CBC, self.iv)
        encrypted = cipher.encrypt(raw)
        return base64.b64encode(encrypted).decode("ascii")

    def verify_url(
        self, msg_signature: str, timestamp: str, nonce: str, echostr: str
    ) -> str:
        if not self.verify_signature(msg_signature, timestamp, nonce, echostr):
            raise WeComCryptoError("URL verification signature mismatch")
        return self.decrypt(echostr)

    def decrypt_callback_xml(
        self, msg_signature: str, timestamp: str, nonce: str, xml_body: str
    ) -> CallbackEvent:
        try:
            root = ET.fromstring(xml_body)
            encrypt_node = root.find("Encrypt")
            if encrypt_node is None or not encrypt_node.text:
                raise WeComCryptoError("Missing <Encrypt> element in callback XML")
            encrypt_text = encrypt_node.text.strip()
        except ET.ParseError as exc:
            raise WeComCryptoError(f"Invalid outer XML: {exc}") from exc

        if not self.verify_signature(msg_signature, timestamp, nonce, encrypt_text):
            raise WeComCryptoError("Callback message signature mismatch")

        inner_xml = self.decrypt(encrypt_text)
        try:
            inner_root = ET.fromstring(inner_xml)
        except ET.ParseError as exc:
            raise WeComCryptoError(f"Invalid decrypted XML: {exc}") from exc

        def get_text(tag: str) -> str:
            node = inner_root.find(tag)
            return (node.text or "").strip() if node is not None else ""

        create_time_raw = get_text("CreateTime")
        return CallbackEvent(
            to_user_name=get_text("ToUserName"),
            create_time=int(create_time_raw) if create_time_raw.isdigit() else 0,
            msg_type=get_text("MsgType"),
            event=get_text("Event"),
            token=get_text("Token"),
            open_kfid=get_text("OpenKfId"),
        )
