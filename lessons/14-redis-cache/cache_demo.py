# Lesson 14: prove the product-search cache works, without trusting the API.
#
# Start the API first (python api.py), then in another terminal:
#   python cache_demo.py             # MISS/HIT, shared keys, invalidation
#   python cache_demo.py --expire    # also wait out the TTL and watch it expire
#
# The API labels every /api/products response with an X-Cache header (HIT, MISS, OFF).
# But that's the API grading its own homework. So for every search we also ask the
# two databases what actually happened:
#
#   MongoDB  top -> products queries     counts find() calls on products. A real HIT adds 0.
#   Redis    INFO stats keyspace_misses  counts GETs that found nothing.  A real HIT adds 0.
#
# Each check compares three answers: what we predict, what the header says, and what
# the database counters prove. All three must agree. Exit code 1 if any check fails.
#
# The Redis counter is server-wide, so run this when nothing else is using Redis.

import argparse
import os
import sys
import time

import redis
import requests
from pymongo import MongoClient

BASE = os.getenv("API_URL", "http://127.0.0.1:8080")
cache = redis.Redis.from_url(
    os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True
)
mongo = MongoClient(os.getenv("MONGO_URL", "mongodb://localhost:27017"))
PRODUCTS = f"{os.getenv('MONGO_DB', 'noidx_10k')}.products"  # the collection the API searches

failures = 0


# ---- Talking to the API ----


def search(**params):
    """GET /api/products. Returns (X-Cache header, milliseconds, results)."""
    start = time.perf_counter()
    response = requests.get(f"{BASE}/api/products", params=params)
    ms = (time.perf_counter() - start) * 1000
    response.raise_for_status()
    return response.headers.get("X-Cache"), ms, response.json()


def patch_price(product_id, price):
    """PATCH /api/products/{id}/price, which also bumps products:version."""
    response = requests.patch(
        f"{BASE}/api/products/{product_id}/price", json={"price": price}
    )
    response.raise_for_status()
    return response.json()


# ---- Asking the databases what really happened ----


def mongo_queries():
    # "top" keeps per-collection counters, so other databases' activity doesn't count.
    totals = mongo.admin.command("top")["totals"]
    return totals.get(PRODUCTS, {}).get("queries", {}).get("count", 0)


def redis_misses():
    return cache.info("stats")["keyspace_misses"]


def observe(**params):
    """Search once, and count what MongoDB and Redis did while it ran."""
    queries_before, misses_before = mongo_queries(), redis_misses()
    header, ms, body = search(**params)
    mongo_used = mongo_queries() - queries_before
    redis_missed = redis_misses() - misses_before

    # The verdict comes from the databases alone, never from the header.
    if mongo_used == 0 and redis_missed == 0:
        proven = "HIT"  # answered without MongoDB, and Redis had the key
    elif mongo_used > 0 and redis_missed > 0:
        proven = "MISS"  # Redis didn't have it, so MongoDB did the work
    else:
        proven = "?"  # inconsistent: something else is using the servers?

    return {"header": header, "proven": proven, "mongo": mongo_used,
            "redis_missed": redis_missed, "ms": ms, "body": body}


def check(label, params, expect):
    global failures
    result = observe(**params)
    ok = expect == result["header"] == result["proven"]
    if not ok:
        failures += 1
    print(
        f"  {'PASS' if ok else 'FAIL'}  {label:<32} expect={expect:<4}  "
        f"header={result['header']:<4}  proven={result['proven']:<4}  "
        f"(mongo finds +{result['mongo']}, redis misses +{result['redis_missed']}, "
        f"{result['ms']:.1f} ms)"
    )
    return result


# ---- The demo ----


def main():
    global failures
    parser = argparse.ArgumentParser()
    parser.add_argument("--expire", action="store_true", help="wait for the TTL to run out")
    args = parser.parse_args()

    try:
        cache.ping()
    except redis.RedisError:
        sys.exit("Redis isn't running, so there is no cache to test (the API will say OFF).")

    term = "lamp"
    lamp = {"q": term, "limit": 25}

    # Make sure we start cold: bumping the version strands every old key.
    # Re-saving a product at its current price changes nothing in MongoDB.
    _, _, rows = search(**lamp)
    if not rows:
        sys.exit(f"No products match {term!r}; pick another term.")
    product = rows[0]
    patch_price(product["id"], product["price"])

    print("\n1. Same search twice: the second answer comes from Redis")
    miss = check("lamp (cold)", lamp, "MISS")
    hit = check("lamp (again)", lamp, "HIT")

    same = hit["body"] == miss["body"]
    failures += not same
    print(f"  {'PASS' if same else 'FAIL'}  cached answer == MongoDB answer")

    # Look at the entry itself. (KEYS is fine on a dev box; never on a busy server.)
    version = cache.get("products:version")
    for key in cache.keys(f"products:v{version}:q={term}:*:limit=25"):
        print(f"        in Redis: {key}  (expires in {cache.ttl(key)} s)")

    print("\n2. Timing: 20 hits vs 20 misses")
    hits = [search(**lamp)[1] for _ in range(20)]
    misses = []
    for _ in range(20):
        patch_price(product["id"], product["price"])  # invalidate, so the next one misses
        misses.append(search(**lamp)[1])
    print(f"        average HIT  {sum(hits) / len(hits):6.2f} ms")
    print(f"        average MISS {sum(misses) / len(misses):6.2f} ms")
    print("        (small catalog + local MongoDB = small gap; the counters are the proof)")

    print("\n3. The key holds every parameter that changes the results")
    check("LAMP (case ignored, same key)", {"q": "LAMP", "limit": 25}, "HIT")
    check("sort=price_asc (new key)", {**lamp, "sort": "price_asc"}, "MISS")
    check("sort=price_asc (again)", {**lamp, "sort": "price_asc"}, "HIT")
    check("limit=10 (new key)", {"q": term, "limit": 10}, "MISS")

    print("\n4. Invalidation: changing a price bumps products:version")
    check("lamp (cached)", lamp, "HIT")
    patch_price(product["id"], product["price"])
    print(f"        PATCH /api/products/{product['id']}/price  ->  "
          f"products:version is now {cache.get('products:version')}")
    check("lamp (after PATCH)", lamp, "MISS")
    check("lamp (again)", lamp, "HIT")

    if args.expire:
        # Use a key nothing else touches, cache it, then ask once a second until it's gone.
        quiet = {"q": term, "limit": 7}
        print("\n5. Expiration: Redis deletes the key on its own (polling once a second)")
        check("limit=7 (cold)", quiet, "MISS")
        start = time.perf_counter()
        while True:
            time.sleep(1)
            result = observe(**quiet)  # a read doesn't reset the TTL
            # Stop at the first real change. (header HIT + proven "?" = other traffic; poll again.)
            if result["header"] != "HIT" or result["proven"] == "MISS":
                break
        seconds = time.perf_counter() - start
        ok = result["header"] == result["proven"] == "MISS"
        failures += not ok
        print(f"  {'PASS' if ok else 'FAIL'}  stayed a HIT for {seconds:.0f} s, then "
              f"header={result['header']} proven={result['proven']}  "
              f"(the server's CACHE_SECONDS)")

    print(f"\n{'All checks passed.' if failures == 0 else f'{failures} check(s) FAILED.'}\n")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
