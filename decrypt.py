#!/usr/bin/env python3
"""Decrypt an Inside Invoice backup file

The encryption key is NEVER stored in this file. Export it first:
    export BACKUP_ENCRYPTION_KEY='<64-hex key used by the backup service>'
"""
import os
import sys
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENCRYPTION_KEY = os.environ.get("BACKUP_ENCRYPTION_KEY", "").strip()

if not ENCRYPTION_KEY:
    sys.exit(
        "BACKUP_ENCRYPTION_KEY is not set.\n"
        "Export it before running:\n"
        "  export BACKUP_ENCRYPTION_KEY='<64-hex backup encryption key>'"
    )
if len(ENCRYPTION_KEY) != 64 or any(c not in "0123456789abcdefABCDEF" for c in ENCRYPTION_KEY):
    sys.exit("BACKUP_ENCRYPTION_KEY must be exactly 64 hexadecimal characters (32 bytes).")

def decrypt(encrypted_file, output_file):
    key = bytes.fromhex(ENCRYPTION_KEY)
    
    with open(encrypted_file, 'rb') as f:
        data = f.read()
    
    version = int.from_bytes(data[0:4], 'big')
    if version != 1:
        raise ValueError(f"Unsupported encryption version: {version}")
    
    iv = data[4:16]
    ciphertext = data[16:]
    
    aesgcm = AESGCM(key)
    plaintext = aesgcm.decrypt(iv, ciphertext, None)
    
    with open(output_file, 'wb') as f:
        f.write(plaintext)
    
    print(f"Decrypted: {output_file} ({len(plaintext)} bytes)")

if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("Usage: python3 decrypt.py <encrypted_file> <output_file>")
        sys.exit(1)
    decrypt(sys.argv[1], sys.argv[2])
