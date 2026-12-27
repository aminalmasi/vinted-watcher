"""Compare identical catalog requests. Only allowlisted signals leave the runner."""
from urllib.parse import urlsplit
import hashlib
import json
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from .benchmark import BASE, ENDPOINT
from .inventory import cards, REFUSED

SIGNALS = {
    "quota": r"quota exceeded|out of credits|insufficient (?:funds|credits|balance)|limit reached|exceeded your|no credits",
    "subscription": r"subscription (?:expired|required|inactive)|plan expired|payment required|upgrade your plan",
    "credentials": r"invalid (?:api[ _-]?)?key|unauthorized|authentication failed|invalid credentials",
    "throttle": r"rate limit|too many requests|concurrency limit",
    "challenge": r"verify (?:that )?you are human|captcha-delivery|just a moment|security check|enable js and disable|challenge-platform",
    "denied": r"access denied|request blocked|forbidden|you have been blocked",
    "upstream": r"bad gateway|gateway timeout|upstream error|failed to scrape|service unavailable|timed out",
    "login": r"sign in to continue|log in to continue|accedi per continuare",
    "empty_catalog": r"nessun risultato|no results found|no items found",
}
STOP = {"quota", "subscription", "credentials", "throttle", "challenge", "denied"}
WORDS = set(("vinted proxyrack prada gucci shoes scarpe search results catalog catalogo "
             "error access denied forbidden captcha verification required security check "
             "limit reached exceeded quota credits subscription plan expired payment "
             "invalid api key unauthorized request blocked rate too many requests "
             "just a moment please wait unavailable service gateway timeout bad "
             "login sign in log accedi non disponibile errore").split())


def safe_words(value):
    return " ".join(w if w in WORDS else "_" for w in re.findall(
        r"[a-z]+", value[:240].lower())[:18])


WORDS.update(("human verify you are a robot bot check challenge security javascript "
              "enable disable cookies browser protection temporarily blocked detected "
              "datadome cloudflare validation checking connection example domain "
              "verifica sicurezza controllo sei un umano attendi momento captcha delivery "
              "failed scrape upstream balance authentication expired denied retry "
              "traffic abnormal suspicious restricted cannot be processed").split())


def header_evidence(headers):
    # Only emit validated values. Never expose cookies, redirect URLs or identifiers.
    out = {}
    for key in ("x-upstream-status", "x-target-status", "x-response-status",
                "x-proxyrack-status", "x-original-status", "x-status-code",
                "x-upstream-status-code", "x-target-status-code"):
        value = headers.get(key, "").strip()
        if re.fullmatch(r"[1-5][0-9]{2}", value):
            out[key] = int(value)
    for key in ("content-length", "retry-after"):
        value = headers.get(key, "")
        if re.fullmatch(r"[0-9]{1,10}", value):
            out[key] = int(value)
    for key in ("cf-ray", "x-datadome", "www-authenticate", "proxy-authenticate"):
        if key in headers:
            out[key + "_present"] = True
    if headers.get("cf-mitigated", "").lower() == "challenge":
        out["cf-mitigated"] = "challenge"
    return out


def readable(value):
    # Short public-facing text only. Never output attributes, scripts or identifiers.
    value = " ".join(value.split())
    for i in range(1, 4):
        secret = os.getenv(f"PROXYRACK_KEY_{i}")
        if secret:
            value = value.replace(secret, "[redacted]")
    if re.search(r"@|://|www\.|cookie|bearer|password|token|api.key|session|[=/<>]|[0-9]{4}|[a-zA-Z]{22}", value, re.I):
        return safe_words(value)
    if len(value) <= 90 and re.fullmatch(r"[a-zA-ZÀ-ÿ0-9 .,!?|:’'…–—-]*", value):
        return value
    return safe_words(value)


def describe(r, control=False):
    body = r.text
    mime = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
    if mime not in ("text/html", "application/json", "text/plain", "application/xml",
                    "application/xhtml+xml", "application/octet-stream"):
        mime = "other"
    record = dict(http=r.status_code, mime=mime, decoded_bytes=len(r.content),
                  fingerprint=hashlib.sha256(r.content).hexdigest()[:16],
                  item_links=body.count("/items/"), product_markers=body.count("productItem"),
                  flight=body.count("self.__next_f.push"), organic=0)
    try:
        found = cards(body)
        record["organic"] = len({c["id"] for c in found if c["url"] and not c["promoted"]})
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        record["parser_error"] = True
    record["headers"] = header_evidence(r.headers)
    snippet = body.strip()[:65536]
    record["sample_truncated"] = len(body.strip()) > len(snippet)
    title = ""
    visible = snippet
    if snippet.startswith("<"):
        page = BeautifulSoup(snippet, "html.parser")
        title = page.title.get_text(strip=True) if page.title else ""
        record["title"] = readable(title)
        record["title_chars"] = len(title)
        body_text = page.body.get_text(" ", strip=True) if page.body else ""
        record["body_text_chars_in_sample"] = len(body_text)
        if not record["organic"]:
            record["body_text"] = readable(body_text)
        record["distinct_listing_ids"] = len(set(re.findall(r"/items/(\d{6,14})", body)))
        tags = ("html", "head", "body", "main", "title", "form", "iframe", "script",
                "noscript", "h1", "h2", "p", "a", "img", "div", "meta")
        record["structure"] = dict(Counter(el.name for el in page.find_all(tags)))
        record["headings"] = [safe_words(h.get_text(" ", strip=True))
                              for h in page.find_all(["h1", "h2"], limit=3)]
        record["script_markers"] = [name for name in
            ("captcha-delivery", "challenge-platform", "datadome", "cf-chl", "turnstile")
            if any(name in str(el).lower() for el in page.find_all(["script", "iframe"]))]
        visible = page.get_text(" ", strip=True)
    elif snippet.startswith(("{", "[")):
        try:
            obj = json.loads(body)
            if isinstance(obj, dict):
                record["json_fields"] = sorted(set(obj) & {"status", "code", "error", "message", "data", "success", "html", "detail"})
                visible = " ".join(str(obj.get(k, "")) for k in ("error", "message", "detail", "code", "status"))
        except ValueError:
            record["invalid_json"] = True
    # All match patterns consist solely of fixed phrases, never surrounding HTML.
    evidence = []
    for label, pattern in SIGNALS.items():
        match = re.search(pattern, visible[:4096], re.I | re.ASCII)
        if match:
            evidence.append(dict(label=label, source="text", marker=match[0].lower()))
    for marker in ("captcha-delivery", "challenge-platform"):
        if marker in snippet.lower():
            evidence.append(dict(label="script_hint", source="html", marker=marker))
    if "cf-mitigated" in record["headers"]:
        evidence.append(dict(label="challenge", source="header", marker="cf-mitigated"))
    record["evidence"] = evidence
    signals = [e["label"] for e in evidence if e["label"] != "script_hint"]
    record["visible_chars_in_sample"] = len(visible)
    record["signals"] = sorted(set(signals))
    if record["headers"].get("cf-mitigated") == "challenge":
        kind = "confirmed_challenge"
    elif r.status_code != 200:
        kind = "http_error"
    elif not snippet:
        kind = "empty_body"
    elif control and title.casefold() == "example domain" and not signals:
        kind = "control_ok"
    elif record["organic"]:
        kind = "catalog"
    elif signals:
        kind = "challenge_text" if signals[0] == "challenge" else signals[0]
    elif record.get("parser_error") or record["product_markers"] or record["item_links"]:
        kind = "unparsed_cards"
    elif control:
        kind = "unexpected_control"
    elif record.get("structure", {}).get("script") and len(visible) < 120:
        kind = "sparse_html"
    else:
        kind = "unrecognized_body"
    record["kind"] = kind
    if kind != "catalog":
        record["sample"] = safe_words(visible)
    return record


BETA = "https://scrape.proxyrack.net/api/v1-beta/"
CONTROL = "https://example.com/"
CATALOG = requests.Request("GET", BASE + "/catalog", params={
    "catalog[]": 16, "order": "newest_first", "brand_ids[]": 567, "page": 1}).prepare().url


def inspect_beta(response, url):
    try:
        doc = response.json()
    except ValueError:
        doc = None
    if (response.status_code != 200 or not isinstance(doc, dict)
            or not isinstance(doc.get("body"), str)
            or not re.fullmatch("[1-5][0-9]{2}", str(doc.get("status_code")))):
        row = describe(response)
        row["envelope_error"] = True
        return row
    target = requests.Response()
    target.status_code = int(doc["status_code"])
    target._content = doc["body"].encode("utf-8")
    target.encoding = "utf-8"
    headers = doc.get("headers") or []
    if isinstance(headers, dict):
        headers = [{"name": k, "value": v} for k, v in headers.items()]
    for h in headers:
        if isinstance(h, dict) and isinstance(h.get("name"), str):
            target.headers[h["name"]] = str(h.get("value", ""))
    row = describe(target, url == CONTROL)
    row["target_http"] = row.pop("http")
    final = urlsplit(doc.get("resolved_url") or "")
    row["same_host"] = final.hostname == urlsplit(url).hostname
    row["same_path"] = final.path.rstrip("/") == urlsplit(url).path.rstrip("/")
    row["login_redirect"] = bool(re.search(r"/(login|register|signup)(/|$)", final.path))
    xhr = (doc.get("render") or {}).get("xhr") or []
    row["xhr_status_counts"] = dict(Counter(str(x.get("status_code")) for x in xhr
        if isinstance(x, dict) and re.fullmatch("[1-5][0-9]{2}", str(x.get("status_code")))))
    return row


def check(index, key, url, mode):
    start = time.monotonic()
    options = dict(timeout=(6, 32), allow_redirects=False)
    try:
        if mode == "legacy":
            r = requests.get(ENDPOINT, params={"api_key": key, "url": url,
                "device_type": "desktop", "premium": "true"}, **options)
            row = describe(r, url == CONTROL)
        else:
            payload = {"url": url, "device_type": "desktop", "premium": True,
                       mode: {"method": "GET"} if mode == "http" else {}}
            r = requests.post(BETA, params={"api_key": key}, json=payload, **options)
            row = inspect_beta(r, url)
        row["api_http"] = r.status_code
        row["api_headers"] = header_evidence(r.headers)
    except requests.RequestException as exc:
        row = dict(kind="transport", error=type(exc).__name__)
    except Exception as exc:
        row = dict(kind="inspection_error", error=type(exc).__name__)
    return dict(row, worker=index, mode=mode, target="control" if url == CONTROL else "vinted",
                seconds=round(time.monotonic()-start, 2))


def refused(row):
    if any(row.get(k) in REFUSED for k in ("api_http", "http", "target_http")):
        return True
    if STOP.intersection(row.get("signals", [])) or row.get("login_redirect"):
        return True
    for headers in (row.get("api_headers", {}), row.get("headers", {})):
        if "cf-mitigated" in headers or any(v in REFUSED for k, v in headers.items()
                                           if k.startswith("x-") and "status" in k):
            return True
    return False


def main():
    keys = [os.getenv(f"PROXYRACK_KEY_{i}") for i in range(1, 4)]
    if not all(keys) or len(set(keys)) != 3:
        raise SystemExit("Require three distinct Oracle keys")
    print("diagnostic_v3 | reference: prior Gucci page 1, 96 product markers, 94 organic", flush=True)
    enabled = {}
    totals = {}
    end = time.monotonic() + 285
    with Path("oracle-diagnostic.jsonl").open("w") as log, ThreadPoolExecutor(3) as pool:
        for url in (CONTROL, CATALOG):
            for mode in ("legacy", "http", "render"):
                if time.monotonic() + 40 > end:
                    print("Time budget reached", flush=True)
                    return
                jobs = [pool.submit(check, i, key, url, mode)
                        for i, key in enumerate(keys, 1)
                        if url == CONTROL or enabled.get((mode, i))]
                stop = False
                for job in jobs:
                    row = job.result()
                    worker = row["worker"]
                    if url == CONTROL:
                        enabled[mode, worker] = row["kind"] == "control_ok"
                    totals[f"{row['target']}_{mode}_{worker}"] = row["kind"]
                    line = json.dumps(row, sort_keys=True, ensure_ascii=False)
                    print("oracle_sample", line, flush=True)
                    print(line, file=log, flush=True)
                    stop |= refused(row)
                if stop:
                    print("Stopped on refusal, login or limit signal", flush=True)
                    print("oracle_summary", json.dumps(totals), flush=True)
                    return
    print("oracle_summary", json.dumps(totals), flush=True)


if __name__ == "__main__":
    main()
