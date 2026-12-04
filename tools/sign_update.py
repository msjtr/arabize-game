"""Signing the update manifest (run by the build; the private key is the GitHub secret UPDATE_SIGNING_KEY).

  python tools/sign_update.py --new-key                 make a key pair ON YOUR OWN PC: keep the private part secret,
                                                         save it as the repository secret UPDATE_SIGNING_KEY
  python tools/sign_update.py --public                  print the public key (hex) for the private key in the env
  python tools/sign_update.py --manifest ZIP VERSION    write update.json + update.json.sig next to the zip
The private key is 32 random bytes in hex. It is read from the environment variable UPDATE_SIGNING_KEY only.
"""
import base64
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from arabize import ed25519  # noqa: E402


def _seed() -> bytes:
    k = os.environ.get("UPDATE_SIGNING_KEY", "").strip()
    if len(k) != 64:
        sys.exit("UPDATE_SIGNING_KEY is not set (64 hex characters)")
    return bytes.fromhex(k)


def main(argv):
    if argv[:1] == ["--new-key"]:
        seed = os.urandom(32)
        print("private (secret UPDATE_SIGNING_KEY):", seed.hex())
        print("public :", ed25519.public_from_seed(seed).hex())
        return 0
    if argv[:1] == ["--public"]:
        print(ed25519.public_from_seed(_seed()).hex())
        return 0
    if argv[:1] == ["--manifest"] and len(argv) >= 3:
        z, version = Path(argv[1]), argv[2]
        h = hashlib.sha256(z.read_bytes()).hexdigest()
        m = {"version": version.lstrip("v"), "file": z.name, "size": z.stat().st_size, "sha256": h,
             "url": f"https://github.com/msjtr/arabize-game/releases/download/{version}/{z.name}"}
        raw = json.dumps(m, ensure_ascii=False, indent=2).encode("utf-8")
        (z.parent / "update.json").write_bytes(raw)
        (z.parent / "update.json.sig").write_text(base64.b64encode(ed25519.sign(_seed(), raw)).decode())
        print(raw.decode())
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
