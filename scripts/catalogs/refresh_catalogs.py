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
import re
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

# Markers that only a complete model carries; part titles say "for RC toys" or
# "6CH receiver", so "toy" and channel counts are not strong enough here.
KIT_MARKERS = [
    "rtf",
    "rtr",
    "bnf",
    "pnp",
    "ready to fly",
    "ready to run",
    "ready to go",
    "gift",
    "kid",
    "children",
    "boy",
    "girl",
    "beginner",
    "adult",
    "foldable",
    "obstacle avoidance",
    "with camera",
    "dual camera",
]

RC_PRODUCT_MARKERS = [
    *KIT_MARKERS,
    "toy",
    "remote control",
    "2.4g",
    "2.4ghz",
    "2ch",
    "3ch",
    "3.5ch",
    "4ch",
    "5ch",
    "6ch",
    "7ch",
    "8ch",
    "9ch",
    "10ch",
    "channel",
    "gyro",
    "altitude hold",
    "4wd",
    "2wd",
    "1:10",
    "1:12",
    "1:14",
    "1:16",
    "1:18",
    "1:20",
    "1:24",
    "1:28",
]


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
    # Apps parse app_sale_price and original_price without null checks and show them
    # side by side, so both must exist and be in the same (target) currency.
    if product.get("target_sale_price"):
        target_currency = product.get("target_sale_price_currency") or "USD"
        normalized["app_sale_price"] = product["target_sale_price"]
        normalized["app_sale_price_currency"] = target_currency
        normalized["sale_price"] = product["target_sale_price"]
        normalized["sale_price_currency"] = target_currency
        if product.get("target_original_price"):
            normalized["original_price"] = product["target_original_price"]
            normalized["original_price_currency"] = target_currency
    if not normalized.get("original_price"):
        normalized["original_price"] = normalized["app_sale_price"]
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
    if product.get("target_sale_price"):
        currency = product.get("target_sale_price_currency") or "USD"
    else:
        currency = product.get("original_price_currency") or "USD"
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
        "originalPriceCurrency": currency,
    }


def matches_keywords(title: str, keywords: list[str], match_all: bool) -> bool:
    if not keywords:
        return True
    haystack = title.lower()
    checks = [keyword.lower() in haystack for keyword in keywords if keyword.strip()]
    if not checks:
        return True
    return all(checks) if match_all else any(checks)


def matches_words(title: str, words: list[str]) -> bool:
    """Whole-word match, so 'esc' does not hit 'descent' and 'part' does not hit 'party'."""
    terms = [re.escape(word.strip().lower()) for word in words if word.strip()]
    if not terms:
        return False
    pattern = r"(?<![a-z0-9])(?:" + "|".join(terms) + r")(?:s|es)?(?![a-z0-9])"
    return re.search(pattern, title.lower()) is not None


def title_fingerprint(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", title.lower())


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


CAMEL_KEYS = [
    "appSalePrice",
    "originalPrice",
    "productDetailUrl",
    "productSmallImageUrls",
    "discount",
    "productMainImageUrl",
    "productVideoUrl",
    "promotionLink",
    "productTitle",
    "originalPriceCurrency",
]
# Fields the shopping apps read from raw feeds, several without null checks
# (e.g. double.parse(json['app_sale_price'])).
RAW_REQUIRED_KEYS = [
    "app_sale_price",
    "original_price",
    "discount",
    "product_small_image_urls",
    "product_detail_url",
    "product_main_image_url",
    "promotion_link",
    "product_title",
    "original_price_currency",
]


def value_shape(value: Any) -> str:
    if isinstance(value, dict):
        return "dict[" + ",".join(sorted(value)) + "]"
    return type(value).__name__


def is_price_text(value: Any) -> bool:
    try:
        float(str(value))
    except ValueError:
        return False
    return isinstance(value, str)


def payload_contract_errors(items: list[dict[str, Any]], schema: str, previous: Any) -> list[str]:
    """Checks a new payload against the app contract and the shape of the file it replaces."""
    keys = CAMEL_KEYS if schema == "camel" else RAW_REQUIRED_KEYS
    reference = previous[0] if isinstance(previous, list) and previous and isinstance(previous[0], dict) else {}
    errors: list[str] = []
    for index, item in enumerate(items):
        if schema == "camel" and list(item) != CAMEL_KEYS:
            errors.append(f"item {index}: camel keys differ: {list(item)}")
        for key in keys:
            value = item.get(key)
            if value is None or (value == "" and key != "productVideoUrl"):
                errors.append(f"item {index}: missing {key}")
                continue
            if key in reference and value_shape(value) != value_shape(reference[key]):
                errors.append(
                    f"item {index}: {key} is {value_shape(value)}, file has {value_shape(reference[key])}"
                )
        if schema == "camel":
            if not isinstance(item.get("appSalePrice"), float) or not isinstance(item.get("originalPrice"), float):
                errors.append(f"item {index}: camel prices must be floats")
            if not isinstance(item.get("discount"), int):
                errors.append(f"item {index}: camel discount must be int")
            if not all(isinstance(url, str) for url in item.get("productSmallImageUrls") or []):
                errors.append(f"item {index}: productSmallImageUrls must be a list of strings")
        else:
            for key in ("app_sale_price", "original_price"):
                if not is_price_text(item.get(key)):
                    errors.append(f"item {index}: {key} is not a numeric string")
            images = item.get("product_small_image_urls")
            if not isinstance(images, dict) or not isinstance(images.get("string"), list):
                errors.append(f"item {index}: product_small_image_urls must be {{'string': [...]}}")
        if len(errors) > 5:
            break
    return errors


def trim_existing_feed(path: Path, count_multiple: int) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(data, list) or len(data) < count_multiple or len(data) % count_multiple == 0:
        return
    write_json(path, data[: len(data) - len(data) % count_multiple])
    print(f"  kept previous file, trimmed to {len(data) - len(data) % count_multiple} products")


def load_manifest() -> dict[str, Any]:
    if not MANIFEST_PATH.exists():
        raise SystemExit(f"Manifest not found: {MANIFEST_PATH}")
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def feed_matches_only(feed: dict[str, Any], only: str | None) -> bool:
    if not only:
        return True
    group = str(feed.get("group", "")).lower()
    output = str(feed.get("output", "")).lower()
    feed_id = str(feed.get("id", "")).lower()
    for needle in (part.lower().strip().strip("/") for part in only.split(",")):
        if needle and (
            group == needle
            or output == needle
            or output.startswith(f"{needle}/")
            or feed_id == needle
            or feed_id.startswith(f"{needle}-")
        ):
            return True
    return False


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
        component_keywords = feed.get("component_keywords") or []
        require_any_keywords = feed.get("require_any_keywords") or []
        count_multiple = int(feed.get("count_multiple", 1))
        parts_ratio = min(float(feed.get("parts_ratio", 0)), 0.9)
        max_per_brand = int(feed.get("max_per_brand", 0))
        match_all = bool(feed.get("match_all_keywords", False))
        whole_word_keywords = bool(feed.get("whole_word_keywords", False))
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

            seen_titles: set[str] = set()
            parts: list[dict[str, Any]] = []
            for product in source_products:
                title = str(product.get("product_title") or "")
                if whole_word_keywords:
                    if keywords and not matches_words(title, keywords):
                        continue
                elif not matches_keywords(title, keywords, match_all):
                    continue
                # Kit titles list their contents (battery, servo, camera...); parts name
                # those components without any complete-product marker.
                is_part = matches_words(title, exclude_keywords) or (
                    matches_words(title, component_keywords) and not matches_words(title, KIT_MARKERS)
                )
                if is_part and parts_ratio <= 0:
                    continue
                if not is_part and require_any_keywords and not matches_words(title, require_any_keywords):
                    continue
                product_id = str(product.get("product_id") or product.get("product_detail_url"))
                fingerprint = title_fingerprint(title)
                if product_id in seen_ids or fingerprint in seen_titles:
                    continue
                seen_ids.add(product_id)
                seen_titles.add(fingerprint)
                (parts if is_part else products).append(product)

            # Titles lead with the brand; cap each one so a single seller can't fill the store.
            if max_per_brand > 0:
                brand_counts: dict[str, int] = {}
                capped: list[dict[str, Any]] = []
                for product in products:
                    brand = title_fingerprint(str(product.get("product_title") or "").split(" ", 1)[0])
                    brand_counts[brand] = brand_counts.get(brand, 0) + 1
                    if brand_counts[brand] <= max_per_brand:
                        capped.append(product)
                products = capped

            # Apps with a Parts section get spare parts appended, capped to a share of the feed.
            if parts_ratio > 0:
                max_parts = int(len(products) * parts_ratio / (1 - parts_ratio))
                products.extend(parts[:max_parts])

            # Some published apps slice the list in chunks of 10 and crash on a partial chunk.
            if count_multiple > 1:
                products = products[: len(products) - len(products) % count_multiple]

            if len(products) < max(min_products, count_multiple):
                raise RuntimeError(
                    f"{feed_id} returned {len(products)} products, below min_products={min_products}"
                )

            serializable = (
                [to_camel_product(product) for product in products]
                if schema == "camel"
                else products
            )

            previous = None
            if output_path.exists():
                try:
                    previous = json.loads(output_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    previous = None
            contract_errors = payload_contract_errors(serializable, schema, previous)
            if contract_errors:
                raise RuntimeError("payload contract failed: " + "; ".join(contract_errors[:5]))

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
            if count_multiple > 1 and not dry_run:
                trim_existing_feed(output_path, count_multiple)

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
    "cover_cases/cover_cases.json": {"category_ids": ["100001205"], "keywords": ["case", "cover"]},
    "dresses/Dresses_.json": {"category_ids": ["200000347"], "keywords": []},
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

    rc_hard_excludes = [
        "spare",
        "replacement",
        "upgrade",
        "part",
        "accessory",
        "accessories",
        "blade",
        "canopy",
        "cable",
        "wire",
        "connector",
        "plug",
        "adapter",
        "screw",
        "bearing",
        "shaft",
        "axle",
        "hub",
        "balance bar",
        "tail rotor",
        "main rotor",
        "rotor head",
        "swashplate",
        "skid",
        "linkage",
        "tail boom",
        "mainboard",
        "pcb",
        "mount",
        "holder",
        "bracket",
        "decal",
        "sticker",
        "tool",
        "program card",
        "flight controller",
        "stabilizer",
        "regulator",
        "ubec",
        "bec",
        "beeper",
        "buzzer",
        "tracker",
        "landing pad",
        "frame kit",
        "vtx",
        "goggle",
        "bag",
        "case",
        "storage",
        "bottle",
        "fuel",
        "radio system",
        "esc",
        "speed controller",
        "power combo",
        "distribution board",
        "frame",
        "cover",
        "for rc",
        "fit for",
        "for dji",
        "for wltoys",
        "for hpi",
        "for traxxas",
        "for axial",
        "for huina",
        "for wpl",
        "for 1",
        "fit 1",
        "pair of",
        "shock tower",
        "silicone oil",
        "oil",
        "spoiler",
        "fender",
        "mudguard",
        "roll bar",
        "reamer",
        "satellite",
        "rx",
        "hull",
        "handrail",
        "ventilator",
        "filter",
        "doll",
        "ramp",
        "sound module",
        "module",
        "conversion kit",
        "bucket",
        "coupler",
        "radiator",
        "dvr",
        "prop",
        "rack",
        "joint",
        "protection plate",
        "flight control",
        "flight controller",
        "stability control",
        "simulator",
    ]
    rc_components = [
        "servo",
        "motor",
        "gear",
        "battery",
        "batteries",
        "lipo",
        "charger",
        "propeller",
        "receiver",
        "transmitter",
        "tire",
        "tyre",
        "wheel",
        "shell",
        "antenna",
        "camera",
        "light",
        "headlight",
        "taillight",
        "spotlight",
        "searchlight",
        "shock absorber",
        "controller",
    ]
    rc_require_any = [*RC_PRODUCT_MARKERS, "drone", "quadcopter", "4k", "hd"]
    # Shared by rc_cars (raw schema) and all_rc_cars (camel schema); identical
    # search phrases let one refresh reuse the same API results for both apps.
    rc_categories = {
        "cars": (
            ["RC car RTR", "RC crawler RTR", "RC drift car", "RC buggy", "RC car toy"],
            ["car", "crawler", "drift", "buggy", "off-road", "off road"],
        ),
        "trucks": (
            ["RC truck RTR", "RC monster truck", "RC excavator", "RC tractor"],
            ["truck", "tractor", "excavator", "bulldozer", "loader", "dump"],
        ),
        "drones": (
            ["RC drone camera", "RC quadcopter", "mini drone toy"],
            ["drone", "quadcopter"],
        ),
        "fpv": (
            ["FPV drone", "FPV racing drone", "FPV drone RTF"],
            ["fpv"],
        ),
        "helicopter": (
            [
                "RC helicopter",
                "remote control helicopter",
                "RC helicopter toy",
                "RC helicopter RTF",
                "RC helicopter 4CH gyro",
                "RC helicopter kids",
            ],
            ["helicopter"],
        ),
        "boat": (
            ["RC boat RTR", "remote control boat", "RC submarine", "RC speed boat"],
            ["boat", "submarine", "ship", "yacht"],
        ),
        "airplane": (
            ["RC airplane", "RC plane RTF", "RC glider", "RC fighter jet"],
            ["airplane", "plane", "glider", "jet", "warbird"],
        ),
        "robots": (
            ["RC robot toy", "robot toy", "RC robot dog", "programmable robot"],
            ["robot"],
        ),
        "animal_robot": (
            ["RC robot toy", "RC robot dog", "RC animal toy", "RC dinosaur"],
            ["robot", "dinosaur", "animal", "dog", "spider", "snake", "shark"],
        ),
        "tank_train": (
            ["RC tank", "remote control tank", "RC train set", "electric train set toy"],
            ["tank", "train", "railway"],
        ),
        "racing": (
            ["RC drift car", "RC racing car", "RC car high speed"],
            ["racing", "drift", "high speed", "race"],
        ),
        "vehicles": (
            ["RC truck RTR", "RC tank", "RC motorcycle"],
            ["truck", "tank", "motorcycle", "tractor"],
        ),
    }
    rc_outputs = [
        ("rc-cars", "rc_cars/RC_Car.json", "cars", "aliexpress_raw"),
        ("rc-fpv-drone", "rc_cars/FPV_Racing_Drone.json", "fpv", "aliexpress_raw"),
        ("rc-airplane", "rc_cars/RC_Airplane.json", "airplane", "aliexpress_raw"),
        ("rc-quadcopter", "rc_cars/RC_Quadcopters.json", "drones", "aliexpress_raw"),
        ("rc-robots", "rc_cars/rc_robots.json", "robots", "aliexpress_raw"),
        ("rc-boat", "rc_cars/RC_Boat.json", "boat", "aliexpress_raw"),
        ("rc-helicopter", "rc_cars/RC_Helicopter.json", "helicopter", "aliexpress_raw"),
        ("rc-vehicles", "rc_cars/rc_onCar_motorcycle_tank.json", "vehicles", "aliexpress_raw"),
        ("all_rc_cars-cars", "all_rc_cars/cars.json", "cars", "camel"),
        ("all_rc_cars-trucks", "all_rc_cars/trucks.json", "trucks", "camel"),
        ("all_rc_cars-quadcopter_drones", "all_rc_cars/quadcopter_drones.json", "drones", "camel"),
        ("all_rc_cars-helicopter", "all_rc_cars/helicopter.json", "helicopter", "camel"),
        ("all_rc_cars-boat_submarine", "all_rc_cars/boat_submarine.json", "boat", "camel"),
        ("all_rc_cars-airplanes", "all_rc_cars/airplanes.json", "airplane", "camel"),
        ("all_rc_cars-animal_robot", "all_rc_cars/animal_robot.json", "animal_robot", "camel"),
        ("all_rc_cars-tank_train", "all_rc_cars/tank_train.json", "tank_train", "camel"),
        ("all_rc_cars-racing", "all_rc_cars/racing.json", "racing", "camel"),
    ]
    for feed_id, output, category, schema in rc_outputs:
        search_keywords, keywords = rc_categories[category]
        feeds = [feed for feed in feeds if feed["output"] != output]
        feeds.append(
            {
                "id": feed_id,
                "group": output.split("/", 1)[0],
                "output": output,
                "category_ids": ["200001385"],
                "keywords": keywords,
                "whole_word_keywords": True,
                "search_keywords": search_keywords,
                "exclude_keywords": rc_hard_excludes,
                "component_keywords": rc_components,
                "require_any_keywords": rc_require_any,
                "schema": schema,
                "pages_to_fetch": 8,
                "min_products": 10,
            }
        )

    # kor_rc_cars is a single feed split in-app into RC Vehicles / FPV / Parts by title
    # keywords (lib/utils/category_keywords.dart), so it mixes all RC searches plus parts.
    kor_output = "kor_rc_cars/rc_cars.json"
    kor_searches = [
        search
        for category in ("cars", "trucks", "racing", "drones", "fpv", "helicopter", "boat", "airplane", "tank_train")
        for search in rc_categories[category][0]
    ]
    kor_searches += ["RC car parts", "RC upgrade parts", "FPV drone parts"]
    feeds = [feed for feed in feeds if feed["output"] != kor_output]
    feeds.append(
        {
            "id": "kor-rc-cars",
            "group": "kor_rc_cars",
            "output": kor_output,
            "category_ids": ["200001385"],
            "keywords": ["rc", "remote control", "fpv", "drone", "quadcopter"],
            "whole_word_keywords": True,
            "search_keywords": list(dict.fromkeys(kor_searches)),
            "exclude_keywords": rc_hard_excludes,
            "component_keywords": rc_components,
            "require_any_keywords": rc_require_any,
            "parts_ratio": 0.2,
            "schema": "aliexpress_raw",
            "pages_to_fetch": 8,
            "min_products": 200,
        }
    )

    # drones and all_drones show this single feed as their whole store; the drone
    # category itself returns mostly parts, so use searches and keep parts a minority.
    drones_output = "drones_quadcopter/Quadcopter_drone.json"
    drone_searches = [
        *rc_categories["drones"][0],
        *rc_categories["fpv"][0],
        "drone 4K camera",
        "GPS drone",
        "foldable drone",
        "obstacle avoidance drone",
        "FPV drone parts",
    ]
    feeds = [feed for feed in feeds if feed["output"] != drones_output]
    feeds.append(
        {
            "id": "drones_quadcopter-Quadcopter_drone",
            "group": "drones_quadcopter",
            "output": drones_output,
            "category_ids": ["200001385"],
            "keywords": ["drone", "quadcopter", "fpv"],
            "whole_word_keywords": True,
            "search_keywords": list(dict.fromkeys(drone_searches)),
            "exclude_keywords": rc_hard_excludes,
            "component_keywords": rc_components,
            "require_any_keywords": rc_require_any,
            "parts_ratio": 0.1,
            "schema": "camel",
            "pages_to_fetch": 8,
            "min_products": 200,
        }
    )

    # mobile_phones and kor_mobiles show this single feed as their whole store; the
    # category hot list is short and dominated by a couple of clone brands.
    phones_output = "mobile_phones/MobilePhones.json"
    phone_searches = [
        "5G smartphone",
        "Xiaomi smartphone",
        "Redmi smartphone",
        "POCO smartphone",
        "Samsung Galaxy smartphone",
        "Honor smartphone",
        "realme smartphone",
        "OnePlus smartphone",
        "rugged smartphone",
        "Oukitel smartphone",
        "Doogee smartphone",
        "Ulefone smartphone",
        "Blackview smartphone",
        "gaming phone",
        "mini smartphone",
        "senior phone big button",
        "flip phone",
        "keypad phone",
    ]
    phone_excludes = [
        "case",
        "cover",
        "screen protector",
        "tempered glass",
        "protective film",
        "charger",
        "adapter",
        "charging cable",
        "usb cable",
        "holder",
        "stand",
        "dock",
        "earphone",
        "headphone",
        "lens",
        "strap",
        "lanyard",
        "sticker",
        "replacement",
        "lcd",
        "display assembly",
        "touch screen digitizer",
        "motherboard",
        "housing",
        "dummy",
        "accessory",
        "accessories",
        "spare part",
    ]
    feeds = [feed for feed in feeds if feed["output"] != phones_output]
    feeds.append(
        {
            "id": "mobile_phones-MobilePhones",
            "group": "mobile_phones",
            "output": phones_output,
            "category_ids": ["5090301"],
            "keywords": [],
            "whole_word_keywords": True,
            "search_keywords": phone_searches,
            "exclude_keywords": phone_excludes,
            "require_any_keywords": ["phone", "smartphone", "cellphone", "mobile", "celular", "telephone"],
            "max_per_brand": 60,
            "schema": "aliexpress_raw",
            "pages_to_fetch": 4,
            "min_products": 200,
        }
    )

    legacy_feeds = [
        ("dresses-legacy-underscore", "dresses/Dresses_.json", "200000347"),
    ]
    for feed_id, output, category_id in legacy_feeds:
        feeds = [feed for feed in feeds if feed["output"] != output]
        feeds.append(
            {
                "id": feed_id,
                "group": output.split("/", 1)[0],
                "output": output,
                "category_ids": [category_id],
                "keywords": [],
                "schema": "aliexpress_raw",
                "pages_to_fetch": 22,
                "min_products": 50,
            }
        )

    # all_rc_cars and cover_cases slice their grids in chunks of 10 (see their
    # category_screen.dart) and crash when a list ends in a partial chunk.
    chunked_groups = {"all_rc_cars", "cover_cases"}
    for feed in feeds:
        if feed["group"] in chunked_groups:
            feed["count_multiple"] = 10
            feed["min_products"] = max(int(feed.get("min_products", 0)), 10)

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
    parser.add_argument(
        "--only",
        help="Comma-separated groups, outputs, or feed ids to refresh (e.g. rc_cars,all_rc_cars).",
    )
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
