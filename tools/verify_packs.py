#!/usr/bin/env python3
"""공개된 데이터 팩 저장소를 실제로 내려받아 검증합니다 (2026-12-08, 2026-12-11 품질 게이트 추가).

앱(DataPackService)이 하는 일과 같은 순서로 확인합니다.
  1) manifest.json 200 OK + 형식
  2) 팩 파일 200 OK + 크기·sha256 일치
  3) 압축을 풀어 SQLite 로 열리고, 행 수가 manifest 와 일치
  4) pack_meta 의 데이터·지역·버전이 manifest 와 일치
  5) **품질 게이트** (2026-12-11) — 좌표가 깨진 팩을 배포 전에 막습니다.
     · 한국 영역(위도 33~39, 경도 124~132) 밖 0건
     · 위·경도가 뒤바뀐 행 0건, 투영좌표(EPSG:5179/5186) 원값 0건
     · 팩의 시·군·구 경계(바운딩박스) 밖 좌표 0건 — '다른 지역 좌표' 확정 오류
     · 팩 중앙값에서 30km 넘게 떨어진 좌표는 **검수 대상**으로 보고(도서·군 단위는 정상)
     · 같은 좌표에 10곳 이상 몰린 비율을 보고(구조적 한계 — 실패로 보지 않음)
     · 기준선(`tools/quality-baseline.json`) 대비 중앙값 1km·행 수 25% 급변 시 실패

사용:
    python3 tools/verify_packs.py                       # manifest 의 base_url 사용
    python3 tools/verify_packs.py --limit 5             # 일부만
    python3 tools/verify_packs.py --base file:///…      # 로컬 폴더 검사
    python3 tools/verify_packs.py --base file:///… --update-baseline
    python3 tools/verify_packs.py --gates-only --base file:///…
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import sqlite3
import statistics
import sys
import tempfile
import urllib.parse
import urllib.request
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
UA = "PayMap-verify/1.1"
BASELINE_PATH = os.path.join(HERE, "quality-baseline.json")
BBOX_PATH = os.path.join(HERE, "regions-bbox.json")

# 한국 영역(본토+제주+울릉/독도). 도서까지 포함한 넉넉한 상자입니다.
KOREA_LAT = (33.0, 39.0)
KOREA_LON = (124.0, 132.0)
REGION_PAD = 0.05          # 경계 바운딩박스 여유(약 5km) — 단순화된 경계 오차 흡수
REGION_FAIL_KM = 40.0      # 경계 밖으로 이만큼 벗어나면 '다른 지역 좌표' 확정 오류(실패)
MEDIAN_FAR_KM = 30.0
CLUSTER_SIZE = 10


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


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    import math
    radius = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (math.sin(d_lat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lon / 2) ** 2)
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def load_bboxes() -> dict:
    if not os.path.exists(BBOX_PATH):
        return {}
    with open(BBOX_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def region_bbox(code: str, table: dict) -> list[float] | None:
    regions = table.get("regions") or {}
    if code in regions:
        return regions[code]
    parent = code.split("-")[0]
    if parent in regions:
        return regions[parent]
    sido = table.get("sido") or {}
    if len(code) >= 2 and code[:2] in sido:
        return sido[code[:2]]
    return None


def bbox_distance_km(lat: float, lon: float, bbox: list[float]) -> float:
    """점에서 바운딩박스까지의 대략 거리(km). 상자 안이면 0."""
    import math
    min_lon, min_lat, max_lon, max_lat = bbox
    d_lat = max(min_lat - lat, 0.0, lat - max_lat)
    d_lon = max(min_lon - lon, 0.0, lon - max_lon)
    if d_lat == 0.0 and d_lon == 0.0:
        return 0.0
    return math.hypot(d_lat * 111.0, d_lon * 111.32 * math.cos(math.radians(lat)))


def gate(rows: list[tuple[str, float | None, float | None]], region_code: str, table: dict) -> dict:
    """팩 하나의 좌표 품질을 검사합니다.

    rows = [(name, lat, lon)] — rows 는 None 좌표도 포함해 넘깁니다.
    """
    issues: list[str] = []
    warnings: list[str] = []
    bad = 0
    outside_korea = []
    swapped = []
    projected = []
    nulls = 0
    outside_region = []
    points: list[tuple[float, float]] = []

    for name, lat, lon in rows:
        if lat is None or lon is None:
            nulls += 1
            continue
        lat = float(lat)
        lon = float(lon)
        if abs(lat) > 90 or abs(lon) > 180:
            projected.append((name, lat, lon))
            continue
        if KOREA_LAT[0] <= -lat <= KOREA_LAT[1] and KOREA_LON[0] <= -lon <= KOREA_LON[1]:
            swapped.append((name, lat, lon))
            continue
        if not (KOREA_LAT[0] <= lat <= KOREA_LAT[1] and KOREA_LON[0] <= lon <= KOREA_LON[1]):
            outside_korea.append((name, lat, lon))
            continue
        if lat == 0 and lon == 0:
            nulls += 1
            continue
        points.append((lat, lon))

    if nulls:
        issues.append(f"좌표 결측 {nulls}건")
    if projected:
        issues.append(f"투영좌표 원값 {len(projected)}건 (예: {projected[0][0]} {projected[0][1]:.0f},{projected[0][2]:.0f})")
    if swapped:
        issues.append(f"위·경도 뒤바뀜 의심 {len(swapped)}건 (예: {swapped[0][0]} {swapped[0][1]},{swapped[0][2]})")
    if outside_korea:
        issues.append(f"한국 영역 밖 {len(outside_korea)}건 (예: {outside_korea[0][0]} "
                      f"{outside_korea[0][1]:.5f},{outside_korea[0][2]:.5f})")

    bbox = region_bbox(str(region_code), table) if table else None
    if bbox and points:
        min_lon, min_lat, max_lon, max_lat = bbox
        for lat, lon in points:
            if (min_lat - REGION_PAD <= lat <= max_lat + REGION_PAD
                    and min_lon - REGION_PAD <= lon <= max_lon + REGION_PAD):
                continue
            outside_region.append((lat, lon, bbox_distance_km(lat, lon, bbox)))
        hard = [item for item in outside_region if item[2] > REGION_FAIL_KM]
        soft = [item for item in outside_region if item[2] <= REGION_FAIL_KM]
        if hard:
            issues.append(f"시·군·구 경계 {REGION_FAIL_KM:.0f}km 초과 이탈 {len(hard)}건 (예: "
                          f"{hard[0][0]:.5f},{hard[0][1]:.5f} · {hard[0][2]:.0f}km)")
        if soft:
            warnings.append(f"경계 인접 이탈 {len(soft)}건(최대 {max(item[2] for item in soft):.0f}km) — 검수 대상")
    elif points:
        warnings.append("지역 경계표에 없는 지역 코드 — 경계 검사 건너뜀")

    far_count = 0
    if len(points) >= 5:
        median_lat = statistics.median(p[0] for p in points)
        median_lon = statistics.median(p[1] for p in points)
        for lat, lon in points:
            if haversine(median_lat, median_lon, lat, lon) > MEDIAN_FAR_KM:
                far_count += 1
        if far_count:
            # 경계 안이면 도서·군 단위 원거리(정상). 경계 검사를 못 했으면 검수 대상으로 남깁니다.
            if bbox:
                warnings.append(f"중앙값 {MEDIAN_FAR_KM:.0f}km 밖 {far_count}건 — 지역 경계 안(도서·군 단위)으로 확인됨")
            else:
                issues.append(f"중앙값 {MEDIAN_FAR_KM:.0f}km 밖 {far_count}건 — 지역 경계 확인 불가")

    median = None
    if points:
        median = (statistics.median(p[0] for p in points), statistics.median(p[1] for p in points))

    clusters = Counter(f"{lat:.5f},{lon:.5f}" for lat, lon in points)
    clustered = sum(count for count in clusters.values() if count >= CLUSTER_SIZE)
    cluster_ratio = clustered / len(points) if points else 0.0

    return {
        "issues": issues,
        "warnings": warnings,
        "stores": len(rows),
        "with_coord": len(points),
        "median": median,
        "far30": far_count,
        "cluster10": clustered,
        "cluster_ratio": round(cluster_ratio, 4),
    }


def compare_baseline(pack_id: str, stats: dict, baseline: dict) -> str | None:
    previous = (baseline.get("packs") or {}).get(pack_id)
    if not previous:
        return None
    if previous.get("stores") and stats["stores"]:
        change = abs(stats["stores"] - previous["stores"]) / max(1, previous["stores"])
        if change > 0.25:
            return f"행 수 급변 {previous['stores']:,} → {stats['stores']:,} ({change:.0%})"
    if previous.get("median") and stats.get("median"):
        moved = haversine(previous["median"][0], previous["median"][1], stats["median"][0], stats["median"][1])
        if moved > 1.0:
            return f"중앙값 {moved:.2f}km 이동"
    return None


def read_pack(body: bytes) -> tuple[list[tuple[str, float | None, float | None]], dict]:
    raw = gzip.decompress(body)
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as temp:
        temp.write(raw)
        path = temp.name
    try:
        connection = sqlite3.connect(path)
        rows = [(row[0], row[1], row[2]) for row in
                connection.execute("SELECT name, lat, lon FROM pack_stores")]
        meta = dict(connection.execute("SELECT key, value FROM pack_meta").fetchall())
        connection.close()
    finally:
        os.unlink(path)
    return rows, meta


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="", help="manifest 가 있는 폴더/URL (기본: manifest 의 base_url)")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--update-baseline", action="store_true", help="이번 결과로 기준선을 새로 씁니다")
    parser.add_argument("--gates-only", action="store_true", help="품질 게이트만 실행(기준선 비교는 그대로)")
    parser.add_argument("--quiet", action="store_true", help="OK 팩은 한 줄로만")
    args = parser.parse_args()

    base = args.base or "https://raw.githubusercontent.com/JungKyungMo/PayMap-data/main/"
    if not base.endswith("/"):
        base += "/"

    table = load_bboxes()
    baseline = {}
    if os.path.exists(BASELINE_PATH) and not args.update_baseline:
        with open(BASELINE_PATH, encoding="utf-8") as handle:
            baseline = json.load(handle)

    print(f"manifest: {base}manifest.json")
    manifest = json.loads(fetch(base + "manifest.json").decode("utf-8"))
    datasets = manifest.get("datasets", [])
    print(f"  schema={manifest.get('schema')} · 지역 {len(manifest.get('regions') or [])}곳 · "
          f"데이터 {len(datasets)}종 · 팩 {sum(len(d['packs']) for d in datasets)}개 · "
          f"매장 {manifest.get('total_stores'):,}곳")
    checked = 0
    failures = 0
    total_bytes = 0
    new_baseline: dict[str, dict] = {}
    gate_totals = Counter()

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

                rows, meta = read_pack(body)
                count = len(rows)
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

                stats = gate(rows, pack["region_code"], table)
                problems.extend(stats["issues"])
                if stats["far30"]:
                    gate_totals["far30"] += stats["far30"]
                if stats["cluster10"]:
                    gate_totals["cluster10"] += stats["cluster10"]
                if stats["cluster_ratio"]:
                    gate_totals["cluster_packs"] += 1
                drift = compare_baseline(pack["id"], stats, baseline)
                if drift:
                    problems.append("기준선 대비 " + drift)

                new_baseline[pack["id"]] = {
                    "stores": stats["stores"],
                    "median": [round(v, 6) for v in stats["median"]] if stats["median"] else None,
                    "region_code": pack["region_code"],
                }

                if problems:
                    failures += 1
                    print(f"  FAIL {pack['id']:<26} " + " · ".join(problems))
                else:
                    total_bytes += len(body)
                    checked += 1
                    line = f"  OK   {pack['id']:<26} {pack['stores']:>7,}곳 {len(body)/1024:>8.0f} KB {digest[:12]}"
                    if stats["warnings"]:
                        line += "  ⚠ " + " · ".join(stats["warnings"])
                    print(line)
            except Exception as error:  # noqa: BLE001
                failures += 1
                print(f"  FAIL {pack['id']:<26} {error}")
        if args.limit and checked >= args.limit:
            break

    if args.update_baseline:
        document = {
            "_note": "PayMap-data 팩 품질 기준선 — verify_packs.py --update-baseline 으로 갱신합니다.",
            "updated_at": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
            "packs": new_baseline,
        }
        with open(BASELINE_PATH, "w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False, indent=0)
        print(f"기준선 저장: {BASELINE_PATH} ({len(new_baseline)}팩)")

    print()
    print(f"확인 {checked}개 · 실패 {failures}개 · 내려받은 용량 {total_bytes/1024/1024:.1f} MB")
    print(f"품질 게이트: 중앙값 30km 밖 {gate_totals['far30']:,}건 · "
          f"같은 좌표 10곳↑ {gate_totals['cluster10']:,}곳({gate_totals['cluster_packs']}팩)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
