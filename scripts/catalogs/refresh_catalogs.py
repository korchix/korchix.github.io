#!/usr/bin/env python3
"""Refresh shopping-app catalogs from the AliExpress affiliate API.

Writes JSON into assets/css/bootstrap/js using catalogs.json.
Credentials come from ALI_APP_KEY and ALI_APP_SECRET.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
CATALOG_ROOT = REPO_ROOT / "assets" / "css" / "bootstrap" / "js"
MANIFEST_PATH = SCRIPT_DIR / "catalogs.json"
REPORT_PATH = SCRIPT_DIR / "last_refresh.json"
ENV_PATH = SCRIPT_DIR / ".env"

API_BASE = "https://api-sg.aliexpress.com"
API_METHOD = "aliexpress.affiliate.hotproduct.download"
QUERY_METHOD = "aliexpress.affiliate.product.query"
TRACKING_ID = "korchix"
APP_SIGNATURE = "sssfffxxgggg"
REQUEST_PAUSE_SECONDS = 0.35
MAX_RETRIES = 3


def load_local_env() -> None:
    if not ENV_PATH.exists():
        return
    for raw_line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = value


def load_credentials() -> tuple[str, str]:
    load_local_env()
    app_key = os.environ.get("ALI_APP_KEY", "").strip()
    app_secret = os.environ.get("ALI_APP_SECRET", "").strip()
    if not app_key or not app_secret:
        raise SystemExit(
            "Missing ALI_APP_KEY or ALI_APP_SECRET. "
            "Set them in the environment, scripts/catalogs/.env, or GitHub Actions secrets."
        )
    return app_key, app_secret


def sign_top_request(params: dict[str, str], app_secret: str) -> str:
    pieces = []
    for key in sorted(params):
        value = params[key]
        if key and value:
            pieces.append(f"{key}{value}")
    payload = "".join(pieces).encode("utf-8")
    digest = hmac.new(app_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return digest.upper()


def ali_request(
    app_key: str,
    app_secret: str,
    biz_params: dict[str, str],
    method: str = API_METHOD,
) -> dict[str, Any]:
    params = {
        "app_key": app_key,
        "v": "2.0",
        "timestamp": str(int(time.time() * 1000)),
        "method": method,
        "format": "json",
        "partner_id": "iop-sdk-java-20181207",
        "sign_method": "sha256",
        "simplify": "true",
    }
    params.update({key: str(value) for key, value in biz_params.items() if value is not None})
    params["sign"] = sign_top_request(params, app_secret)

    url = f"{API_BASE}/sync?method={urllib.parse.quote(method)}"
    body = urllib.parse.urlencode(params).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
            "Accept": "application/json",
        },
    )

    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                raw = response.read().decode("utf-8")
            return json.loads(raw)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            last_error = error
            time.sleep(attempt)
    raise RuntimeError(f"AliExpress request failed: {last_error}")


def extract_products(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if "error_response" in payload:
        error = payload["error_response"]
        raise RuntimeError(f"AliExpress error: {error}")

    result_block = payload.get("resp_result") or payload
    resp_code = result_block.get("resp_code", payload.get("resp_code"))
    if resp_code in (405, "405"):
        return []
    if resp_code not in (None, 200, "200"):
        raise RuntimeError(f"AliExpress resp_code={resp_code}: {payload}")

    result = result_block.get("result") or result_block
    products = result.get("products") or []
    if isinstance(products, dict):
        products = products.get("product") or products.get("products") or []
    if not isinstance(products, list):
        return []
    return [product for product in products if isinstance(product, dict)]


def normalize_image_urls(product: dict[str, Any]) -> list[str]:
    raw = product.get("product_small_image_urls")
    if isinstance(raw, dict):
        raw = raw.get("string") or raw.get("product_small_image_url") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raw = []
    urls = [str(url) for url in raw if url]
    main_image = product.get("product_main_image_url")
    if main_image and main_image not in urls:
        urls.insert(0, str(main_image))
    return urls


def normalize_product(product: dict[str, Any]) -> dict[str, Any] | None:
    if not product.get("app_sale_price") and not product.get("target_sale_price"):
        return None
    if not product.get("product_title") or not product.get("product_main_image_url"):
        return None

    normalized = dict(product)
    normalized["product_small_image_urls"] = {"string": normalize_image_urls(product)}
    if not normalized.get("promotion_link"):
        normalized["promotion_link"] = normalized.get("product_detail_url")
    return normalized


def parse_discount(value: Any) -> int:
    if value is None:
        return 0
    text = str(value).replace("%", "").strip()
    try:
        return int(float(text))
    except ValueError:
        return 0


def parse_price(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    return float(str(value).replace(",", ""))


def to_camel_product(product: dict[str, Any]) -> dict[str, Any]:
    sale_price = product.get("target_sale_price") or product.get("app_sale_price")
    original_price = product.get("target_original_price") or product.get("original_price")
    return {
        "appSalePrice": parse_price(sale_price),
        "originalPrice": parse_price(original_price or sale_price),
        "productDetailUrl": product.get("product_detail_url"),
        "productSmallImageUrls": normalize_image_urls(product),
        "discount": parse_discount(product.get("discount")),
        "productMainImageUrl": product.get("product_main_image_url"),
        "productVideoUrl": product.get("product_video_url") or "",
        "promotionLink": product.get("promotion_link") or product.get("product_detail_url"),
        "productTitle": product.get("product_title"),
        "originalPriceCurrency": product.get("original_price_currency")
        or product.get("target_sale_price_currency")
        or "USD",
    }


def matches_keywords(title: str, keywords: list[str], match_all: bool) -> bool:
    if not keywords:
        return True
    haystack = title.lower()
    checks = [keyword.lower() in haystack for keyword in keywords if keyword.strip()]
    if not checks:
        return True
    return all(checks) if match_all else any(checks)


def matches_excluded_keywords(title: str, exclude_keywords: list[str]) -> bool:
    haystack = title.lower()
    return any(keyword.lower() in haystack for keyword in exclude_keywords if keyword.strip())


def fetch_query_products(
    app_key: str,
    app_secret: str,
    keywords: str,
    category_id: str | None,
    pages_to_fetch: int,
    page_size: int,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for page in range(1, pages_to_fetch + 1):
        biz_params = {
            "keywords": keywords,
            "page_no": str(page),
            "page_size": str(page_size),
            "target_currency": "USD",
            "target_language": "EN",
            "tracking_id": TRACKING_ID,
            "ship_to_country": "US",
        }
        if category_id:
            biz_params["category_ids"] = str(category_id)
        payload = ali_request(app_key, app_secret, biz_params, method=QUERY_METHOD)
        products = extract_products(payload)
        if not products:
            break
        for product in products:
            normalized = normalize_product(product)
            if normalized is None:
                continue
            product_id = str(normalized.get("product_id") or normalized.get("product_detail_url"))
            if product_id in seen_ids:
                continue
            seen_ids.add(product_id)
            collected.append(normalized)
        time.sleep(REQUEST_PAUSE_SECONDS)

    return collected


def fetch_category_products(
    app_key: str,
    app_secret: str,
    category_id: str,
    pages_to_fetch: int,
    page_size: int,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for page in range(1, pages_to_fetch + 1):
        payload = ali_request(
            app_key,
            app_secret,
            {
                "app_signature": APP_SIGNATURE,
                "category_id": str(category_id),
                "locale_site": "global",
                "page_no": str(page),
                "page_size": str(page_size),
                "target_currency": "USD",
                "target_language": "EN",
                "tracking_id": TRACKING_ID,
                "country": "US",
            },
        )
        products = extract_products(payload)
        if not products:
            break

        for product in products:
            normalized = normalize_product(product)
            if normalized is None:
                continue
            product_id = str(normalized.get("product_id") or normalized.get("product_detail_url"))
            if product_id in seen_ids:
                continue
            seen_ids.add(product_id)
            collected.append(normalized)

        time.sleep(REQUEST_PAUSE_SECONDS)

    return collected


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp_path.replace(path)


def load_manifest() -> dict[str, Any]:
    if not MANIFEST_PATH.exists():
        raise SystemExit(f"Manifest not found: {MANIFEST_PATH}")
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def feed_matches_only(feed: dict[str, Any], only: str | None) -> bool:
    if not only:
        return True
    needle = only.lower().strip("/")
    group = str(feed.get("group", "")).lower()
    output = str(feed.get("output", "")).lower()
    feed_id = str(feed.get("id", "")).lower()
    return (
        group == needle
        or output == needle
        or output.startswith(f"{needle}/")
        or feed_id == needle
        or feed_id.startswith(f"{needle}-")
    )


def refresh_feeds(only: str | None, dry_run: bool) -> int:
    app_key, app_secret = load_credentials()
    manifest = load_manifest()
    defaults = manifest.get("defaults", {})
    feeds = [feed for feed in manifest.get("feeds", []) if feed_matches_only(feed, only)]
    if not feeds:
        raise SystemExit("No feeds matched the requested filter.")

    category_cache: dict[tuple[str, int, int], list[dict[str, Any]]] = {}
    report = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "feeds": [],
        "failed": [],
    }

    for feed in feeds:
        feed_id = feed["id"]
        output_rel = feed["output"]
        output_path = CATALOG_ROOT / output_rel
        pages = int(feed.get("pages_to_fetch", defaults.get("pages_to_fetch", 16)))
        page_size = int(feed.get("page_size", defaults.get("page_size", 50)))
        min_products = int(feed.get("min_products", defaults.get("min_products", 20)))
        schema = feed.get("schema", "aliexpress_raw")
        keywords = feed.get("keywords") or []
        search_keywords = feed.get("search_keywords") or []
        exclude_keywords = feed.get("exclude_keywords") or []
        require_any_keywords = feed.get("require_any_keywords") or []
        match_all = bool(feed.get("match_all_keywords", False))
        category_ids = [str(category_id) for category_id in feed.get("category_ids", [])]

        print(f"Refreshing {feed_id} -> {output_rel}")
        try:
            products: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            source_products: list[dict[str, Any]] = []

            if search_keywords:
                for search_keyword in search_keywords:
                    cache_key = (f"query:{search_keyword}:{','.join(category_ids)}", pages, page_size)
                    if cache_key not in category_cache:
                        category_id = category_ids[0] if category_ids else None
                        category_cache[cache_key] = fetch_query_products(
                            app_key,
                            app_secret,
                            search_keyword,
                            category_id,
                            pages,
                            page_size,
                        )
                    source_products.extend(category_cache[cache_key])
            else:
                for category_id in category_ids:
                    cache_key = (category_id, pages, page_size)
                    if cache_key not in category_cache:
                        category_cache[cache_key] = fetch_category_products(
                            app_key, app_secret, category_id, pages, page_size
                        )
                    source_products.extend(category_cache[cache_key])

            for product in source_products:
                title = str(product.get("product_title") or "")
                if not matches_keywords(title, keywords, match_all):
                    continue
                if matches_excluded_keywords(title, exclude_keywords):
                    continue
                if require_any_keywords and not matches_keywords(title, require_any_keywords, False):
                    continue
                product_id = str(product.get("product_id") or product.get("product_detail_url"))
                if product_id in seen_ids:
                    continue
                seen_ids.add(product_id)
                products.append(product)

            if len(products) < min_products:
                raise RuntimeError(
                    f"{feed_id} returned {len(products)} products, below min_products={min_products}"
                )

            serializable = (
                [to_camel_product(product) for product in products]
                if schema == "camel"
                else products
            )

            if dry_run:
                print(f"  dry-run: {len(serializable)} products")
            else:
                write_json(output_path, serializable)
                print(f"  wrote {len(serializable)} products")

            report["feeds"].append(
                {
                    "id": feed_id,
                    "output": output_rel,
                    "count": len(serializable),
                    "schema": schema,
                }
            )
        except Exception as error:  # noqa: BLE001 - keep other feeds running
            print(f"  FAILED: {error}", file=sys.stderr)
            report["failed"].append({"id": feed_id, "error": str(error)})

    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    if not dry_run:
        write_json(REPORT_PATH, report)

    if report["failed"]:
        print(f"Completed with {len(report['failed'])} failed feed(s).", file=sys.stderr)
        return 1
    print(f"Refreshed {len(report['feeds'])} feed(s).")
    return 0


def detect_schema(sample: dict[str, Any]) -> str:
    if "product_title" in sample or "app_sale_price" in sample:
        return "aliexpress_raw"
    return "camel"


FALLBACK_FEEDS = {
    "all_plussize/dress_dresses.json": {"category_ids": ["201516501"], "keywords": ["dress"]},
    "all_plussize/fashion.json": {"category_ids": ["201516501"], "keywords": []},
    "all_plussize/outerwear_blazer_jacket_parka_Coat_sleeve.json": {
        "category_ids": ["201516501"],
        "keywords": ["jacket", "coat", "blazer", "parka", "outerwear"],
    },
    "all_plussize/pants_leggings_jeans.json": {
        "category_ids": ["201516501"],
        "keywords": ["pant", "legging", "jean"],
    },
    "all_plussize/sexy.json": {"category_ids": ["201516501"], "keywords": ["sexy", "lingerie"]},
    "all_plussize/t-shirt_shirt_blouse.json": {
        "category_ids": ["201516501"],
        "keywords": ["shirt", "blouse", "tee"],
    },
    "all_rc_cars/airplanes.json": {"category_ids": ["200001385"], "keywords": ["airplane", "plane", "aircraft"]},
    "all_rc_cars/animal_robot.json": {"category_ids": ["200001385"], "keywords": ["robot", "robotic"]},
    "all_rc_cars/boat_submarine.json": {"category_ids": ["200001385"], "keywords": ["boat", "submarine"]},
    "all_rc_cars/cars.json": {"category_ids": ["200001385"], "keywords": ["rc car", "crawler", "drift", "buggy"]},
    "all_rc_cars/helicopter.json": {"category_ids": ["200001385"], "keywords": ["helicopter"]},
    "all_rc_cars/quadcopter_drones.json": {"category_ids": ["200001385"], "keywords": ["drone", "quadcopter", "fpv"]},
    "all_rc_cars/racing.json": {"category_ids": ["200001385"], "keywords": ["racing", "drift"]},
    "all_rc_cars/tank_train.json": {"category_ids": ["200001385"], "keywords": ["tank", "train", "railway"]},
    "all_rc_cars/trucks.json": {"category_ids": ["200001385"], "keywords": ["truck", "tractor"]},
    "cover_cases/cover_cases.json": {"category_ids": ["100001205"], "keywords": ["case", "cover"]},
    "dresses/Dresses_.json": {"category_ids": ["200000347"], "keywords": []},
    "drones_quadcopter/Quadcopter_drone.json": {
        "category_ids": ["200001385"],
        "keywords": ["drone", "quadcopter", "fpv"],
    },
    "sunglasses/sunGlasses.json": {"category_ids": ["200000440"], "keywords": ["sunglass", "eyewear"]},
    "womenshoes/heels.json": {"category_ids": ["200133142"], "keywords": ["heel"]},
    "womenshoes/boots.json": {"category_ids": ["200133142"], "keywords": ["boot"]},
    "womenshoes/Sneakers.json": {"category_ids": ["200133142", "200000950"], "keywords": ["sneaker"]},
    "womenshoes/Fashion.json": {"category_ids": ["200133142"], "keywords": []},
    "womenshoes/Sandals.json": {"category_ids": ["200133142"], "keywords": ["sandal"]},
    "womenshoes/flats_loafers.json": {"category_ids": ["200133142"], "keywords": ["flat", "loafer"]},
    "womenshoes/Slippers.json": {"category_ids": ["200133142"], "keywords": ["slipper"]},
    "womenshoes/FlipFlop_Nonslip.json": {"category_ids": ["200133142"], "keywords": ["flip", "flop"]},
    "menshoes/Oxford_classic.json": {"category_ids": ["200131145"], "keywords": ["oxford"]},
    "menshoes/running_sneakers_Vulcanize.json": {
        "category_ids": ["200131145", "200000950"],
        "keywords": ["sneaker", "running"],
    },
    "menshoes/Wedding_Business_formalShoes.json": {
        "category_ids": ["200131145"],
        "keywords": ["formal", "oxford", "business"],
    },
    "menshoes/Casual.json": {"category_ids": ["200131145"], "keywords": ["casual"]},
    "menshoes/boots.json": {"category_ids": ["200131145"], "keywords": ["boot"]},
    "menshoes/Loafers.json": {"category_ids": ["200131145"], "keywords": ["loafer"]},
    "menshoes/sport.json": {"category_ids": ["200131145", "200000950"], "keywords": ["sport"]},
    "menshoes/sandals.json": {"category_ids": ["200131145"], "keywords": ["sandal"]},
    "menshoes/Slippers_flipFlops.json": {"category_ids": ["200131145"], "keywords": ["slipper", "flip"]},
    "nails/stickers_decals.json": {"category_ids": ["200001147"], "keywords": ["sticker", "decal"]},
    "nails/glitter.json": {"category_ids": ["200001147"], "keywords": ["glitter"]},
    "nails/rhinestones.json": {"category_ids": ["200001147"], "keywords": ["rhinestone"]},
    "nails/polish.json": {"category_ids": ["200001147"], "keywords": ["polish"]},
    "nails/gel.json": {"category_ids": ["200001147"], "keywords": ["gel"]},
    "nails/acrylic.json": {"category_ids": ["200001147"], "keywords": ["acrylic"]},
    "nails/manicurePedicure.json": {"category_ids": ["200001147"], "keywords": ["manicure", "pedicure"]},
    "nails/tools.json": {"category_ids": ["200001147"], "keywords": ["tool"]},
    "nails/accessories.json": {"category_ids": ["200001147"], "keywords": []},
    "nails/dryer.json": {"category_ids": ["200001147"], "keywords": ["dryer", "lamp"]},
    "nails/setsNkits.json": {"category_ids": ["200001147"], "keywords": ["kit", "set"]},
    "nails/drill.json": {"category_ids": ["200001147"], "keywords": ["drill"]},
}


def live_app_outputs() -> set[str]:
    apps_root = Path("/Users/saidkorchi/DevProjects/Prod_Apps")
    outputs: set[str] = set()
    if not apps_root.exists():
        return outputs
    for constants in apps_root.glob("**/lib/utils/constants.dart"):
        text = constants.read_text(encoding="utf-8", errors="replace")
        for url in text.split("https://raw.githubusercontent.com/korchix/korchix.github.io"):
            if "/js/" not in url or ".json" not in url:
                continue
            relative = url.split("/js/", 1)[1]
            relative = relative.split(".json", 1)[0] + ".json"
            relative = relative.strip().strip("'\"")
            if relative.endswith(".json"):
                outputs.add(relative)
    outputs.discard("aligadgets/slider.json")
    outputs.discard("rc_cars/ad/app.json")
    return outputs


def rebuild_manifest() -> None:
    feeds: list[dict[str, Any]] = []
    live_outputs = live_app_outputs()

    json_files = sorted(CATALOG_ROOT.rglob("*.json"))
    skip_names = {
        "slider.json",
        "app.json",
        "app_2_promotions.json",
        "last_refresh.json",
        "catalogs.json",
    }

    for path in json_files:
        if path.name in skip_names or "/ad/" in str(path).replace("\\", "/"):
            continue
        relative = path.relative_to(CATALOG_ROOT).as_posix()
        if relative.startswith("old_dir/") or relative.startswith("tiksaver/"):
            continue
        if live_outputs and relative not in live_outputs and relative not in FALLBACK_FEEDS:
            continue
        if path.name.endswith("_b.json"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            continue

        sample = data[0]
        schema = detect_schema(sample)
        fallback = FALLBACK_FEEDS.get(relative, {})
        category_id = sample.get("second_level_category_id") or sample.get("first_level_category_id")
        category_ids = fallback.get("category_ids") or ([str(category_id)] if category_id is not None else [])
        if not category_ids:
            continue

        feeds.append(
            {
                "id": relative.replace("/", "-").replace(".json", ""),
                "group": relative.split("/", 1)[0],
                "output": relative,
                "category_ids": [str(category_id) for category_id in category_ids],
                "keywords": fallback.get("keywords", []),
                "schema": schema,
                "min_products": 8 if fallback.get("keywords") else 20,
            }
        )

    rc_part_excludes = [
        "servo",
        "esc",
        "motor",
        "gear",
        "bearing",
        "screw",
        "tire",
        "tyre",
        "wheel",
        "battery",
        "charger",
        "propeller",
        "receiver",
        "transmitter",
        "spare",
        "replacement",
        "upgrade",
        "parts",
        "part ",
        "accessory",
        "accessories",
        "shell",
        "axle",
        "hub",
        "antenna",
        "camera",
        "cable",
        "connector",
    ]
    complete_product_terms = ["rtr", "rtf", "toy", "remote control", "ready to"]
    rc_feeds = [
        ("rc-cars", "rc_cars/RC_Car.json", ["RC car RTR", "RC crawler RTR", "RC drift car"], ["rc car", "crawler", "drift", "buggy"]),
        ("rc-fpv-drone", "rc_cars/FPV_Racing_Drone.json", ["FPV drone", "FPV racing drone", "ready to fly drone"], ["fpv", "drone"]),
        ("rc-airplane", "rc_cars/RC_Airplane.json", ["RC airplane", "RC plane kit"], ["airplane", "plane", "aircraft"]),
        ("rc-quadcopter", "rc_cars/RC_Quadcopters.json", ["RC quadcopter", "RC drone"], ["quadcopter", "drone"]),
        ("rc-robots", "rc_cars/rc_robots.json", ["RC robot toy", "robot toy"], ["robot"]),
        ("rc-boat", "rc_cars/RC_Boat.json", ["RC boat RTR", "remote control boat"], ["boat", "submarine"]),
        ("rc-helicopter", "rc_cars/RC_Helicopter.json", ["RC helicopter", "remote control helicopter", "RC helicopter toy"], ["helicopter"]),
        (
            "rc-vehicles",
            "rc_cars/rc_onCar_motorcycle_tank.json",
            ["RC truck RTR", "RC tank", "RC motorcycle"],
            ["truck", "tank", "motorcycle", "tractor"],
        ),
        ("kor-rc-cars", "kor_rc_cars/rc_cars.json", [], []),
        ("dresses-legacy-underscore", "dresses/Dresses_.json", [], []),
    ]
    for feed_id, output, search_keywords, keywords in rc_feeds:
        feeds = [feed for feed in feeds if feed["output"] != output]
        feeds.append(
            {
                "id": feed_id,
                "group": output.split("/", 1)[0],
                "output": output,
                "category_ids": ["200000347"] if output.startswith("dresses/") else ["200001385"],
                "keywords": keywords,
                "search_keywords": search_keywords,
                "exclude_keywords": rc_part_excludes if search_keywords else [],
                "require_any_keywords": complete_product_terms if search_keywords else [],
                "schema": "aliexpress_raw",
                "pages_to_fetch": 10 if search_keywords else 22,
                "min_products": 5 if search_keywords else 50,
            }
        )

    manifest = {
        "defaults": {
            "pages_to_fetch": 22,
            "page_size": 50,
            "min_products": 20,
        },
        "feeds": sorted(feeds, key=lambda feed: feed["output"]),
    }
    write_json(MANIFEST_PATH, manifest)
    print(f"Wrote {len(feeds)} feeds to {MANIFEST_PATH}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Refresh AliExpress catalogs for shopping apps.")
    parser.add_argument("--only", help="Refresh feeds whose id, group, or output contains this text.")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and validate without writing catalog files.")
    parser.add_argument("--rebuild-manifest", action="store_true", help="Rebuild catalogs.json from existing JSON files.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.rebuild_manifest:
        rebuild_manifest()
        return 0
    return refresh_feeds(only=args.only, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
