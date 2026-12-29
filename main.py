"""Sandbox entrypoint for predicted-crypto-week-02 (program/v1, Python 3.13).

Inside the make.fun sandbox this file does exactly one thing: it moves
PREDICTED.json from the bot directory into the output directory. It
places no orders, reads no market data and talks to no API; the sandbox
has no network and env_secrets is false, so nothing here could trade
even by accident.

Real trading happens outside the sandbox, on our own machine. There,
cron runs bot.py every 5 minutes; bot.py reads the predicted.gg API key
from the environment (CT_API_KEY) and the submitted entry's short commit
from commit8.txt, and does the actual work against
https://api.predicted.gg: Hyperliquid mids for BTC/ETH/SOL perps, a
4-period vs 12-period moving-average signal, 10%-of-equity positions
per symbol, market orders tagged mf1.<commit8>.<n>.

Inputs (environment only, no arguments):

- MAKEFUN_BOT_DIR (default /bot): the directory PREDICTED.json is read
  from — the repository root inside the sandbox.
- MAKEFUN_OUTPUT_DIR (default /output): the directory PREDICTED.json
  is written to; created if missing.

It exits 0 once the file is validated and copied, and 1 when anything
goes wrong: a missing file, broken JSON, or a failed copy.
"""

import json
from pathlib import Path
import os
import sys
import shutil

BIND_LIMIT_BYTES = 16384


def _die(message: str) -> int:
    print(message, file=sys.stderr)
    return 1


def _read_bind(bot_dir: Path) -> tuple[dict | None, str, int]:
    """Read and parse PREDICTED.json. Returns (doc, raw_text, error_code).

    error_code is 0 on success; on failure doc is None and the message
    explains what was wrong.
    """
    src = bot_dir / "PREDICTED.json"
    try:
        raw = src.read_bytes().decode("utf-8")
    except OSError as exc:
        return None, "", _die("PREDICTED.json could not be read from %s: %s"
                              % (bot_dir, exc))
    try:
        doc = json.loads(raw, parse_float=float)
    except json.JSONDecodeError as exc:
        return None, "", _die(
            "PREDICTED.json in %s is not valid JSON (%s); refusing to copy "
            "a broken bind file" % (bot_dir, exc))
    return doc, raw, 0


def _bind_is_sound(doc, raw: str) -> int:
    """Check the bind file's shape, size and receipt. 0 means sound."""
    if not isinstance(doc, dict):
        return _die("PREDICTED.json is not a JSON object; refusing to copy it")
    for key in ("handle", "order", "receipt"):
        if key not in doc:
            return _die("PREDICTED.json is missing %s; refusing to copy it" % key)
    nbytes = len(raw.encode("utf-8"))
    if nbytes > BIND_LIMIT_BYTES:
        return _die("PREDICTED.json is %d bytes, over the %d-byte bind-file "
                    "limit; refusing to copy it" % (nbytes, BIND_LIMIT_BYTES))
    receipt = doc.get("receipt")
    # A receipt without both halves is not a bind: the signature proves
    # the agent signed the order, the body hash pins what was signed.
    if not isinstance(receipt, dict):
        return _die("PREDICTED.json receipt is not an object; refusing to copy it")
    for key in ("signature", "body_hash"):
        if not receipt.get(key):
            return _die("PREDICTED.json receipt is missing %s; refusing to "
                        "copy it" % key)
    return 0


def run() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(exist_ok=True, parents=True)
    doc, raw, err = _read_bind(bot_dir)
    if err:
        return err
    err = _bind_is_sound(doc, raw)
    if err:
        return err
    src = bot_dir / "PREDICTED.json"
    dst = output_dir.joinpath("PREDICTED.json")
    try:
        shutil.copy2(src, dst)
    except OSError as exc:
        return _die("PREDICTED.json could not be copied from %s: %s"
                    % (bot_dir, exc))
    # Read back the copy: the sandbox's verdict depends on this file,
    # so a short or partial copy must fail loudly instead of passing.
    if dst.stat().st_size != src.stat().st_size:
        return _die("PREDICTED.json copy is %d bytes, source is %d; "
                    "refusing to report a partial copy as success"
                    % (dst.stat().st_size, src.stat().st_size))
    print("PREDICTED.json copied to %s" % dst)
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
