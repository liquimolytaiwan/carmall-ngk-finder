#!/usr/bin/env python3
"""Re-fetch CarMall's NGK spark-plug products (price + stock) from Cyberbiz.

Same approach as the wiper finder: the storefront exposes /sitemap.xml and a public
/products/<handle>.json per product, with no key and no CORS header — so the data has
to be baked in at build time rather than fetched from the browser.

Every NGK plug listing is a single-variant product whose `sku` IS the NGK part number
(e.g. CR7HDX-S), which is what lets build_data.py join straight onto the NGK finder data.

Writes ngk_products.json and ngk_products_status.json (when prices were last fetched).

When CarMall can't be reached
-----------------------------
From 2026-12-17 every refresh that landed on a GitHub runner in AWS us-west-2 (this repo,
carmall-wiper-finder and carmall-parts-finder alike) had each TLS handshake to
carmall.com.tw reset after ~30s, for the whole run, while runs on Azure runners at the
same hour were fine. Retrying inside the run therefore rarely helps, and failing the job
also threw away the rest of the refresh (the weekly NGK re-crawl, the rebuild).

So a *connection* failure (reset, timeout, 5xx, 429) that outlasts the retry budget keeps
the previous ngk_products.json byte-for-byte, warns, and exits 0 so data.json is still
rebuilt. A *data* failure — 404 on a product, unparsable JSON, no plugs in the sitemap —
still fails red, because those mean CarMall changed something and need a human.

Trying another runner comes first. Each job in a workflow gets a fresh runner (a probe on
2026-12-22: 18 chained jobs, 18 different IPs; the 2 that landed on us-west-2 failed and
the next job, on Azure, worked). So the workflow runs this script with --no-fallback in up
to three separate jobs: exit code 75 means "unreachable from this runner, try another".
Only when all of them were unreachable does the refresh job call --keep-previous, which
keeps the old prices and warns.

Stale prices must not go unnoticed: ngk_products_status.json records the last good fetch,
and once that is older than STALE_MAX_HOURS the workflow's last step fails the run.
"""
import datetime, http.client, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
SITE = os.environ.get("NGK_SITE", "https://www.carmall.com.tw").rstrip("/")
PRODUCTS = os.path.join(BASE, "ngk_products.json")
STATUS = os.path.join(BASE, "ngk_products_status.json")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124 Safari/537.36")
# Handles that must be fetched even if the sitemap lags behind (cf. HELLA on the wiper side).
EXTRA_HANDLES = []

# One budget shared by every request in the run, so 13 requests can't each burn a full
# backoff. Env overrides exist for local tests.
RETRY_BUDGET = float(os.environ.get("NGK_RETRY_BUDGET", "300"))   # seconds
REQUEST_TIMEOUT = float(os.environ.get("NGK_REQUEST_TIMEOUT", "30"))
BACKOFF_FIRST, BACKOFF_CAP = 5.0, 60.0
MIN_ATTEMPT = 3.0   # don't start a retry with less time than this left in the budget
# Two scheduled runs a day: 48h is about four refreshes in a row without fresh prices.
STALE_MAX_HOURS = float(os.environ.get("NGK_STALE_MAX_HOURS", "48"))


class Unreachable(Exception):
    """CarMall could not be reached (as opposed to answering with something wrong)."""


def transient(e):
    if isinstance(e, urllib.error.HTTPError):       # subclass of URLError: check first
        return e.code == 429 or e.code >= 500
    # URLError, ConnectionResetError, TimeoutError and ssl.SSLError are all OSError.
    return isinstance(e, (OSError, http.client.HTTPException))


_deadline = None


def get(url):
    """GET with exponential backoff on connection-level failures, within the shared
    RETRY_BUDGET. Every URL gets one attempt; retries only happen while budget is left,
    and none starts after it runs out. Raises Unreachable then; non-transient errors
    (e.g. 404) are raised as-is on the first try."""
    global _deadline
    if _deadline is None:
        _deadline = time.monotonic() + RETRY_BUDGET
    wait, attempt, timeout = BACKOFF_FIRST, 0, REQUEST_TIMEOUT
    while True:
        attempt += 1
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept": "application/json, text/xml, */*"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            if not transient(e):
                raise
            left = _deadline - time.monotonic() - wait
            if left < MIN_ATTEMPT:
                raise Unreachable(f"{url}: {e} (attempt {attempt}, retry budget spent)") from e
            print(f"  retry {attempt} for {url} in {wait:.0f}s: {e}", flush=True)
            time.sleep(wait)
            left = _deadline - time.monotonic()
            if left < MIN_ATTEMPT:
                raise Unreachable(f"{url}: {e} (attempt {attempt}, retry budget spent)") from e
            timeout = min(REQUEST_TIMEOUT, left)
            wait = min(wait * 2, BACKOFF_CAP)


def is_plug(handle):
    return bool(re.search(r"ngk|火星塞|spark", handle, re.I))


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def gh_output(**kv):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


def gh_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(text + "\n")


def fetch_all():
    sm = get(SITE + "/sitemap.xml")
    urls = sorted(set(re.findall(r"https://www\.carmall\.com\.tw/products/[^< ]+", sm)))
    handles = [h for h in (urllib.parse.unquote(u.rsplit("/products/", 1)[-1]) for u in urls)
               if is_plug(h)]
    for h in EXTRA_HANDLES:
        if h not in handles:
            handles.append(h)

    out, fail = [], []
    for h in handles:
        url = SITE + "/products/" + urllib.parse.quote(h, safe="-") + ".json"
        try:
            d = json.loads(get(url))
        except Unreachable as e:
            # A product that already answered wrongly (404, bad JSON) is a data problem a
            # human must see; don't let a later dropped connection turn that into a quiet
            # "kept the old prices".
            if fail:
                fail.append((h, str(e)))
                break
            raise
        except Exception as e:
            fail.append((h, str(e)))
            continue
        for v in d.get("variants", []):
            sku = (v.get("sku") or "").strip().upper()
            if not sku:
                continue
            out.append({
                "sku": sku,
                "title": d.get("title"),
                "handle": d.get("handle"),
                "url": "https://www.carmall.com.tw" + (d.get("url") or ("/products/" + h)),
                "price": v.get("price"),
                "qty": v.get("inventory_quantity"),
                "available": bool(v.get("available")),
                "variant_id": v.get("id"),
                "vendor": d.get("vendor"),
                "product_type": d.get("product_type"),
            })
    out.sort(key=lambda x: x["sku"])
    return out, fail


def keep_previous(reason):
    """CarMall unreachable: leave ngk_products.json untouched and say so loudly."""
    if not os.path.exists(PRODUCTS):
        print(f"ERROR: CarMall unreachable and no previous ngk_products.json: {reason}",
              file=sys.stderr)
        sys.exit(1)
    last = None
    try:
        last = datetime.datetime.fromisoformat(json.load(open(STATUS))["last_success"])
        if last.tzinfo is None:
            last = None                    # can't tell how old it is: treat as unknown
    except (OSError, ValueError, KeyError, TypeError):
        pass
    age_h = (now_utc() - last).total_seconds() / 3600 if last else None
    too_old = age_h is None or age_h > STALE_MAX_HOURS
    age_txt = f"{age_h:.0f} 小時前" if age_h is not None else "時間不明"
    when = last.astimezone(datetime.timezone(datetime.timedelta(hours=8))).strftime(
        "%Y-%m-%d %H:%M") + "（台灣）" if last else "不明"
    print(f"CarMall unreachable: {reason}")
    print(f"::warning title=價格庫存這次沒更新::連不上 CarMall，沿用上一次抓到的價格庫存"
          f"（{when}，{age_txt}）。其餘資料照常重建。")
    gh_summary(f"### ⚠️ 價格庫存這次沒更新\n連不上 CarMall，沿用 {when} 抓到的資料（{age_txt}）。\n\n"
               f"原因：`{reason}`")
    gh_output(stale="true", stale_hours=f"{age_h:.1f}" if age_h is not None else "unknown",
              last_success=when, max_hours=f"{STALE_MAX_HOURS:g}",
              too_old="true" if too_old else "false")


EXIT_UNREACHABLE = 75   # EX_TEMPFAIL: the workflow tries again on another runner


def main():
    args = sys.argv[1:]
    if args[:1] == ["--keep-previous"]:
        # Called by the workflow after every runner it tried was unreachable.
        keep_previous(" ".join(args[1:]) or "every attempt was unreachable")
        return
    no_fallback = args == ["--no-fallback"]
    if args and not no_fallback:
        sys.exit("usage: fetch_products.py [--no-fallback | --keep-previous REASON]")
    try:
        out, fail = fetch_all()
    except Unreachable as e:
        if no_fallback:
            print(f"CarMall unreachable from this runner: {e}")
            sys.exit(EXIT_UNREACHABLE)
        keep_previous(str(e))
        return

    print(f"NGK products: {len(out)} SKUs | failures: {len(fail)}")
    for f in fail:
        print("  FAIL", f[0], f[1])

    # Never overwrite good inventory with a partial fetch. A dropped SKU does not fail
    # loudly downstream — it silently turns every bike using that plug into "out of
    # stock" and removes its buy button until the next good run. These failures are
    # CarMall answering wrongly (404, bad JSON), not a dropped connection, so go red.
    if fail:
        print(f"ERROR: {len(fail)} product(s) failed to fetch; keeping previous "
              f"ngk_products.json rather than publishing partial inventory",
              file=sys.stderr)
        sys.exit(1)
    if not out:
        print("ERROR: no products fetched", file=sys.stderr)
        sys.exit(1)

    json.dump(out, open(PRODUCTS, "w"), ensure_ascii=False, indent=1)
    with open(STATUS, "w") as f:
        json.dump({"last_success": now_utc().isoformat(timespec="seconds"), "skus": len(out)},
                  f, indent=1)
        f.write("\n")
    gh_output(stale="false", too_old="false")


if __name__ == "__main__":
    main()
