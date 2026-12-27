"""Compare identical catalog requests. Only allowlisted signals leave the runner."""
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
        record["title"] = safe_words(title)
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
    if not record["organic"]:
        for marker in ("captcha-delivery", "challenge-platform"):
            if marker in snippet.lower():
                evidence.append(dict(label="challenge", source="html", marker=marker))
        if "cf-mitigated" in record["headers"]:
            evidence.append(dict(label="challenge", source="header", marker="cf-mitigated"))
    record["evidence"] = evidence
    signals = [e["label"] for e in evidence]
    record["visible_chars_in_sample"] = len(visible)
    record["signals"] = sorted(set(signals))
    if r.status_code != 200:
        kind = "http_error"
    elif not snippet:
        kind = "empty_body"
    elif control and title.casefold() == "example domain" and not signals:
        kind = "control_ok"
    elif record["organic"]:
        kind = "catalog"
    elif signals:
        kind = signals[0]
    elif record.get("parser_error") or record["product_markers"] or record["item_links"]:
        kind = "unparsed_cards"
    elif control:
        kind = "unexpected_control"
    else:
        kind = "unrecognized_body"
    record["kind"] = kind
    if kind != "catalog":
        record["sample"] = safe_words(visible)
    return record


def check(index, key, url):
    start = time.monotonic()
    try:
        r = requests.get(ENDPOINT, params={"api_key": key, "url": url,
                         "device_type": "desktop", "premium": "true"},
                         timeout=(10, 40), allow_redirects=False)
        row = describe(r, control=url == "https://example.com/")
    except requests.RequestException as exc:
        row = dict(kind="transport", error=type(exc).__name__)
    except Exception as exc:
        # Never serialize exception messages containing request URLs or keys.
        row = dict(kind="inspection_error", error=type(exc).__name__)
    return dict(row, worker=index, seconds=round(time.monotonic()-start, 2))


def main():
    keys = [os.getenv(f"PROXYRACK_KEY_{i}") for i in range(1, 4)]
    if not all(keys) or len(set(keys)) != 3:
        raise SystemExit("Require three distinct Oracle keys")
    output = Path("oracle-diagnostic.jsonl")
    totals = [Counter() for _ in keys]
    with output.open("w") as log, ThreadPoolExecutor(3) as pool:
        print("diagnostic_v2 neutral control then matched catalog requests", flush=True)
        for brand, page in [(None, None), (567, 1), (3573, 1), (567, 2), (3573, 2)]:
            url = requests.Request("GET", BASE + "/catalog", params={
                "catalog[]": 16, "order": "newest_first", "brand_ids[]": brand, "page": page}).prepare().url
            if brand is None:
                url = "https://example.com/"
            jobs = [pool.submit(check, i, key, url) for i, key in enumerate(keys, 1)]
            stop = False
            for job in jobs:
                row = dict(job.result(), brand=brand, page=page, target="vinted" if brand else "control")
                totals[row["worker"]-1][row["kind"]] += 1
                line = json.dumps(row, sort_keys=True)
                print("oracle_sample", line, flush=True)
                print(line, file=log, flush=True)
                reported_refusal = any(v in REFUSED for k, v in row.get("headers", {}).items()
                                       if k.startswith("x-") and "status" in k)
                if (row.get("http") in REFUSED or reported_refusal
                        or STOP.intersection(row.get("signals", []))):
                    stop = True
            if stop:
                print("Stopping after refusal or limit signal", flush=True)
                break
    print("oracle_summary", json.dumps(dict(enumerate(totals, 1))), flush=True)


if __name__ == "__main__":
    main()
