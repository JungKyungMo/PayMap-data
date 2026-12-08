#!/usr/bin/env python3
"""공개된 데이터 팩 저장소를 실제로 내려받아 검증합니다 (2026-12-08).

앱(DataPackService)이 하는 일과 같은 순서로 확인합니다.
  1) manifest.json 200 OK + 형식
  2) 팩 파일 200 OK + 크기·sha256 일치
  3) 압축을 풀어 SQLite 로 열리고, 행 수가 manifest 와 일치
  4) pack_meta 의 데이터·지역·버전이 manifest 와 일치

사용:
    python3 tools/verify_packs.py                       # manifest 의 base_url 사용
    python3 tools/verify_packs.py --limit 5             # 일부만
    python3 tools/verify_packs.py --base file:///…      # 로컬 폴더 검사
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
UA = "PayMap-verify/1.0"


def fetch(url: str, timeout: int = 120) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "file":
        with open(parsed.path, "rb") as fp:
            return fp.read()
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status} {url}")
        return response.read()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="", help="manifest 가 있는 폴더/URL (기본: manifest 의 base_url)")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    base = args.base or "https://raw.githubusercontent.com/JungKyungMo/PayMap-data/main/"
    if not base.endswith("/"):
        base += "/"

    print(f"manifest: {base}manifest.json")
    manifest = json.loads(fetch(base + "manifest.json").decode("utf-8"))
    datasets = manifest.get("datasets", [])
    print(f"  schema={manifest.get('schema')} · 지역 {len(manifest.get('regions') or [])}곳 · "
          f"데이터 {len(datasets)}종 · 팩 {sum(len(d['packs']) for d in datasets)}개 · "
          f"매장 {manifest.get('total_stores'):,}곳")
    checked = 0
    failures = 0
    total_bytes = 0

    region_codes = {region["code"] for region in manifest.get("regions") or []}
    missing = sorted({pack["region_code"] for dataset in datasets for pack in dataset["packs"]} - region_codes)
    if missing:
        failures += 1
        print("  FAIL 기준표에 없는 지역 코드: " + ", ".join(missing[:10]))

    for dataset in datasets:
        for pack in dataset["packs"]:
            if args.limit and checked >= args.limit:
                break
            url = base + pack["path"]
            try:
                body = fetch(url)
                problems = []
                if len(body) != pack["bytes"]:
                    problems.append(f"크기 {len(body):,} != {pack['bytes']:,}")
                digest = hashlib.sha256(body).hexdigest()
                if digest != pack["sha256"]:
                    problems.append("sha256 불일치")

                raw = gzip.decompress(body)
                with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as temp:
                    temp.write(raw)
                    path = temp.name
                try:
                    connection = sqlite3.connect(path)
                    count = connection.execute("SELECT COUNT(*) FROM pack_stores").fetchone()[0]
                    meta = dict(connection.execute("SELECT key, value FROM pack_meta").fetchall())
                    connection.close()
                finally:
                    os.unlink(path)

                if count != pack["stores"]:
                    problems.append(f"행 {count:,} != {pack['stores']:,}")
                expected_payment = pack.get("payment_code") or dataset.get("payment_code") or ""
                checks = [("dataset", dataset["id"]), ("region_code", pack["region_code"]),
                          ("version", pack["version"])]
                if expected_payment:
                    checks.append(("payment_code", expected_payment))
                for key, expected in checks:
                    if str(meta.get(key)) != str(expected):
                        problems.append(f"meta.{key} {meta.get(key)} != {expected}")

                if problems:
                    failures += 1
                    print(f"  FAIL {pack['id']:<26} " + " · ".join(problems))
                else:
                    total_bytes += len(body)
                    checked += 1
                    print(f"  OK   {pack['id']:<26} {pack['stores']:>7,}곳 {len(body)/1024:>8.0f} KB {digest[:12]}")
            except Exception as error:  # noqa: BLE001
                failures += 1
                print(f"  FAIL {pack['id']:<18} {error}")
        if args.limit and checked >= args.limit:
            break

    print()
    print(f"확인 {checked}개 · 실패 {failures}개 · 내려받은 용량 {total_bytes/1024/1024:.1f} MB")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
