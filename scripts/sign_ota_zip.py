#!/usr/bin/env python3
"""Sign a ZIP file with an Android OTA whole-file signature (AOSP verifier.cpp format)."""
import os
import struct
import subprocess
import sys
import tempfile

EOCD_SIG = b"PK\x05\x06"
FOOTER_MAGIC = b"\xff\xff"
PREFIX = b"signed by SignApk\x00"


def find_eocd(data: bytes) -> int:
    start = max(0, len(data) - 65557)
    idx = data.rfind(EOCD_SIG, start)
    if idx < 0:
        raise ValueError("ZIP EOCD signature not found")
    orig_comment_len = struct.unpack_from("<H", data, idx + 20)[0]
    if idx + 22 + orig_comment_len != len(data):
        raise ValueError("Invalid ZIP EOCD comment length")
    return idx


def sign_ota_zip(in_zip: str, out_zip: str, cert_pem: str, key_file: str) -> None:
    with open(in_zip, "rb") as f:
        raw = f.read()

    eocd_idx = find_eocd(raw)
    signed_payload = raw[: eocd_idx + 20]

    with tempfile.TemporaryDirectory() as td:
        payload_path = os.path.join(td, "payload.bin")
        sig_path = os.path.join(td, "sig.der")
        key_pem_path = os.path.join(td, "key.pem")

        with open(payload_path, "wb") as f:
            f.write(signed_payload)

        with open(key_file, "rb") as f:
            key_head = f.read(16)
        if key_head.startswith(b"-----BEGIN"):
            key_arg = key_file
        else:
            subprocess.run(
                [
                    "openssl", "pkcs8", "-inform", "DER", "-nocrypt",
                    "-in", key_file, "-out", key_pem_path,
                ],
                check=True,
            )
            key_arg = key_pem_path

        subprocess.run(
            [
                "openssl", "cms", "-sign",
                "-binary", "-noattr", "-md", "sha256",
                "-in", payload_path,
                "-signer", cert_pem,
                "-inkey", key_arg,
                "-outform", "DER",
                "-out", sig_path,
            ],
            check=True,
        )

        with open(sig_path, "rb") as f:
            sig_der = f.read()

    if EOCD_SIG in sig_der:
        raise ValueError("Unexpected EOCD magic inside DER signature")

    sig_start = len(sig_der) + 6
    comment_size = len(PREFIX) + sig_start
    if comment_size > 0xFFFF:
        raise ValueError(f"Comment too large: {comment_size}")

    footer = struct.pack("<H2sH", sig_start, FOOTER_MAGIC, comment_size)
    new_comment_len = struct.pack("<H", comment_size)

    with open(out_zip, "wb") as f:
        f.write(signed_payload)
        f.write(new_comment_len)
        f.write(PREFIX)
        f.write(sig_der)
        f.write(footer)


def verify_aosp_ota(zip_path: str, cert_pem: str) -> None:
    with open(zip_path, "rb") as f:
        data = f.read()
    length = len(data)
    sig_start, magic, comment_size = struct.unpack("<H2sH", data[-6:])
    if magic != FOOTER_MAGIC:
        raise ValueError(f"Bad footer magic: {magic!r}")
    if not (6 < sig_start <= comment_size):
        raise ValueError(f"Bad sig_start={sig_start}, comment_size={comment_size}")

    eocd_size = comment_size + 22
    eocd_pos = length - eocd_size
    if data[eocd_pos : eocd_pos + 4] != EOCD_SIG:
        raise ValueError("EOCD magic mismatch")
    if struct.unpack_from("<H", data, eocd_pos + 20)[0] != comment_size:
        raise ValueError("EOCD comment_len mismatch")
    if data.find(EOCD_SIG, eocd_pos + 4) != -1:
        raise ValueError("Duplicate EOCD magic in comment")

    signed_len = length - eocd_size + 22 - 2
    sig_der = data[length - sig_start : length - 6]

    with tempfile.TemporaryDirectory() as td:
        p_bin = os.path.join(td, "signed.bin")
        s_der = os.path.join(td, "sig.der")
        with open(p_bin, "wb") as f:
            f.write(data[:signed_len])
        with open(s_der, "wb") as f:
            f.write(sig_der)
        subprocess.run(
            [
                "openssl", "cms", "-verify",
                "-binary", "-inform", "DER",
                "-in", s_der,
                "-content", p_bin,
                "-noverify",
                "-certfile", cert_pem,
                "-out", os.devnull,
            ],
            check=True,
        )


if __name__ == "__main__":
    if len(sys.argv) != 5:
        print(f"Usage: {sys.argv[0]} <in.zip> <out.zip> <cert.x509.pem> <key.pk8|pem>")
        sys.exit(1)
    sign_ota_zip(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4])
    verify_aosp_ota(sys.argv[2], sys.argv[3])
    print(f"Signed and verified OTA ZIP: {sys.argv[2]}")
