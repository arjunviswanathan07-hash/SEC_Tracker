from __future__ import annotations

from datetime import datetime, timedelta, date
from typing import Any, Dict, List, Optional, Tuple
import time

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from lxml import etree

app = FastAPI(title="Insider Signal Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

HEADERS = {
    # SEC asks for a descriptive User-Agent for scripted access.
    "User-Agent": "Arjun Viswanathan (arjunviswanathan@example.com)",
    "Accept-Encoding": "gzip, deflate",
}

# Keep this moderate. SEC fair-access guidance is 10 req/sec max.
REQUEST_DELAY_SECONDS = 0.2
HTTP_TIMEOUT = 20

# Replace / expand this with your target universe.
UNIVERSE: List[Tuple[str, str]] = [
    ("MHH", "0000927653"),
    ("TOI", "0001792427"),
    ("COE", "0001768719"),
    ("GF", "0000784199"),
    ("TSM", "0001046179"),
    ("MESO", "0001345099"),
    ("NMM", "0001415921"),
    ("BETR", "0001866757"),
    ("LW", "0001679273"),
    ("CMTV", "0000712408"),
    ("ALT", "0001326190"),
    ("VALE", "0000917851"),
    ("LULU", "0001397187"),
    ("CAR", "0000723612"),   # Avis Budget
    ("HYMC", "0001718405"),  # Hycroft Mining
    ("KOD", "0001468742"),
    ("SGLT", "0001498600"),
    ("FGBI", "0000070520"),
]

session = requests.Session()
session.headers.update(HEADERS)


def throttled_get(url: str) -> requests.Response:
    time.sleep(REQUEST_DELAY_SECONDS)
    return session.get(url, timeout=HTTP_TIMEOUT)


def parse_date_safe(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    value = value.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    return None


def parse_float_safe(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value.replace(",", "").strip())
    except Exception:
        return None


def fetch_company_submissions(cik: str) -> Optional[Dict[str, Any]]:
    url = f"https://data.sec.gov/submissions/CIK{cik}.json"
    resp = throttled_get(url)
    if resp.status_code != 200:
        return None
    try:
        return resp.json()
    except Exception:
        return None


def fetch_recent_form4_accessions(cik: str, max_filings: int = 30) -> List[Dict[str, Any]]:
    """
    Returns recent Form 4/4A filings from the SEC submissions JSON.
    """
    data = fetch_company_submissions(cik)
    if not data:
        return []

    recent = data.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    accessions = recent.get("accessionNumber", [])
    filing_dates = recent.get("filingDate", [])
    primary_docs = recent.get("primaryDocument", [])

    out: List[Dict[str, Any]] = []
    for idx, form in enumerate(forms):
        if form not in {"4", "4/A"}:
            continue
        accession_with_dashes = accessions[idx]
        accession = accession_with_dashes.replace("-", "")
        filing_date = filing_dates[idx] if idx < len(filing_dates) else None
        primary_doc = primary_docs[idx] if idx < len(primary_docs) else None

        out.append(
            {
                "form": form,
                "accession": accession,
                "accession_with_dashes": accession_with_dashes,
                "filing_date": filing_date,
                "primary_document": primary_doc,
            }
        )

        if len(out) >= max_filings:
            break

    return out


def fetch_filing_index(cik: str, accession: str) -> Optional[Dict[str, Any]]:
    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession}/index.json"
    resp = throttled_get(url)
    if resp.status_code != 200:
        return None
    try:
        return resp.json()
    except Exception:
        return None


def candidate_xml_urls(cik: str, accession: str) -> List[str]:
    """
    Build ordered XML candidates from the filing index.
    Prefer ownership/form4-like XMLs.
    """
    index_json = fetch_filing_index(cik, accession)
    if not index_json:
        return []

    items = index_json.get("directory", {}).get("item", [])
    names = [item.get("name", "") for item in items if item.get("name", "").lower().endswith(".xml")]

    def score(name: str) -> Tuple[int, str]:
        lower = name.lower()
        if "ownership" in lower:
            return (0, lower)
        if "form4" in lower:
            return (1, lower)
        if "primary" in lower:
            return (2, lower)
        return (3, lower)

    ordered = sorted(names, key=score)
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession}"
    return [f"{base}/{name}" for name in ordered]


def fetch_first_valid_ownership_xml_root(cik: str, accession: str) -> Optional[etree._Element]:
    for xml_url in candidate_xml_urls(cik, accession):
        resp = throttled_get(xml_url)
        if resp.status_code != 200:
            continue
        content = resp.content
        if not content or b"<html" in content.lower():
            continue
        try:
            root = etree.fromstring(content)
        except Exception:
            continue

        tag = etree.QName(root.tag).localname if hasattr(root.tag, "startswith") else str(root.tag)
        if tag.lower() == "ownershipdocument":
            return root

    return None


def text_first(node: etree._Element, xpath: str) -> Optional[str]:
    vals = node.xpath(xpath)
    if not vals:
        return None
    value = vals[0]
    if isinstance(value, etree._Element):
        return value.text.strip() if value.text else None
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def parse_form4_transactions(
    cik: str,
    ticker: str,
    accession: str,
    filing_date_str: Optional[str],
) -> List[Dict[str, Any]]:
    """
    Parse one ownership XML into transaction rows.
    Focuses on non-derivative transactions because that's where common-stock
    open market buys/sells usually appear.
    """
    root = fetch_first_valid_ownership_xml_root(cik, accession)
    if root is None:
        return []

    issuer_name = text_first(root, "//*[local-name()='issuerName']/text()")
    filing_date = parse_date_safe(filing_date_str)

    owner_names = root.xpath("//*[local-name()='reportingOwner']/*[local-name()='reportingOwnerId']/*[local-name()='rptOwnerName']/text()")
    owners = [o.strip() for o in owner_names if isinstance(o, str) and o.strip()]

    tx_nodes = root.xpath("//*[local-name()='nonDerivativeTransaction']")
    transactions: List[Dict[str, Any]] = []

    for tx in tx_nodes:
        security_title = text_first(tx, ".//*[local-name()='securityTitle']/*[local-name()='value']/text()")
        tx_date_str = text_first(tx, ".//*[local-name()='transactionDate']/*[local-name()='value']/text()")
        tx_date = parse_date_safe(tx_date_str) or filing_date

        tx_code = text_first(tx, ".//*[local-name()='transactionCoding']/*[local-name()='transactionCode']/text()")
        acquired_disposed = text_first(tx, ".//*[local-name()='transactionAcquiredDisposedCode']/*[local-name()='value']/text()")
        shares = parse_float_safe(text_first(tx, ".//*[local-name()='transactionShares']/*[local-name()='value']/text()"))
        price = parse_float_safe(text_first(tx, ".//*[local-name()='transactionPricePerShare']/*[local-name()='value']/text()"))
        ownership_form = text_first(tx, ".//*[local-name()='directOrIndirectOwnership']/*[local-name()='value']/text()")
        shares_after = parse_float_safe(text_first(tx, ".//*[local-name()='sharesOwnedFollowingTransaction']/*[local-name()='value']/text()"))

        value = None
        if shares is not None and price is not None:
            value = shares * price

        # Heuristic: if multiple reporting owners exist, attach them all.
        # For many filings there's just one reporting owner anyway.
        insider_name = owners[0] if owners else None

        transactions.append(
            {
                "ticker": ticker,
                "companyName": issuer_name,
                "cik": cik,
                "accession": accession,
                "filingDate": filing_date.isoformat() if filing_date else None,
                "transactionDate": tx_date.isoformat() if tx_date else None,
                "insiderName": insider_name,
                "allReportingOwners": owners,
                "securityTitle": security_title,
                "transactionCode": tx_code,
                "acquiredDisposed": acquired_disposed,
                "shares": shares,
                "price": price,
                "value": round(value, 2) if value is not None else None,
                "ownershipForm": ownership_form,
                "sharesOwnedFollowing": shares_after,
            }
        )

    return transactions


def collect_universe_transactions(
    universe: List[Tuple[str, str]],
    lookback_days: int = 180,
    max_filings_per_company: int = 30,
) -> List[Dict[str, Any]]:
    cutoff = date.today() - timedelta(days=lookback_days)
    all_transactions: List[Dict[str, Any]] = []

    for ticker, cik in universe:
        filings = fetch_recent_form4_accessions(cik, max_filings=max_filings_per_company)
        for filing in filings:
            filing_date = parse_date_safe(filing.get("filing_date"))
            if filing_date and filing_date < cutoff:
                continue

            txs = parse_form4_transactions(
                cik=cik,
                ticker=ticker,
                accession=filing["accession"],
                filing_date_str=filing.get("filing_date"),
            )
            all_transactions.extend(txs)

    return all_transactions


def summarize_transactions(transactions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_ticker: Dict[str, Dict[str, Any]] = {}

    for tx in transactions:
        ticker = tx["ticker"]
        bucket = by_ticker.setdefault(
            ticker,
            {
                "ticker": ticker,
                "companyName": tx.get("companyName"),
                "buyValue": 0.0,
                "sellValue": 0.0,
                "buyShares": 0.0,
                "sellShares": 0.0,
                "buyers": set(),
                "sellers": set(),
                "transactionCount": 0,
                "buyTransactionCount": 0,
                "sellTransactionCount": 0,
                "codesSeen": set(),
            },
        )

        bucket["transactionCount"] += 1
        code = tx.get("transactionCode")
        if code:
            bucket["codesSeen"].add(code)

        shares = tx.get("shares") or 0.0
        value = tx.get("value") or 0.0
        insider = tx.get("insiderName")

        if code == "P":
            bucket["buyValue"] += value
            bucket["buyShares"] += shares
            bucket["buyTransactionCount"] += 1
            if insider:
                bucket["buyers"].add(insider)
        elif code == "S":
            bucket["sellValue"] += value
            bucket["sellShares"] += shares
            bucket["sellTransactionCount"] += 1
            if insider:
                bucket["sellers"].add(insider)

    results: List[Dict[str, Any]] = []
    for _, bucket in by_ticker.items():
        results.append(
            {
                "ticker": bucket["ticker"],
                "companyName": bucket["companyName"],
                "buyValue": round(bucket["buyValue"], 2),
                "sellValue": round(bucket["sellValue"], 2),
                "buyShares": round(bucket["buyShares"], 2),
                "sellShares": round(bucket["sellShares"], 2),
                "numBuyers": len(bucket["buyers"]),
                "numSellers": len(bucket["sellers"]),
                "transactionCount": bucket["transactionCount"],
                "buyTransactionCount": bucket["buyTransactionCount"],
                "sellTransactionCount": bucket["sellTransactionCount"],
                "codesSeen": sorted(bucket["codesSeen"]),
                "hasBuySignal": bucket["buyValue"] > 0,
                "hasSellActivity": bucket["sellValue"] > 0,
            }
        )

    results.sort(key=lambda row: (row["buyValue"], row["sellValue"]), reverse=True)
    return results


@app.get("/api/health")
def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.get("/api/overview")
def overview(
    lookback_days: int = Query(180, ge=1, le=730),
    max_filings_per_company: int = Query(20, ge=1, le=100),
) -> List[Dict[str, Any]]:
    transactions = collect_universe_transactions(
        UNIVERSE,
        lookback_days=lookback_days,
        max_filings_per_company=max_filings_per_company,
    )
    return summarize_transactions(transactions)


@app.get("/api/transactions")
def transactions(
    lookback_days: int = Query(180, ge=1, le=730),
    codes: str = Query("P,S"),
    max_filings_per_company: int = Query(20, ge=1, le=100),
) -> List[Dict[str, Any]]:
    allowed_codes = {c.strip().upper() for c in codes.split(",") if c.strip()}
    txs = collect_universe_transactions(
        UNIVERSE,
        lookback_days=lookback_days,
        max_filings_per_company=max_filings_per_company,
    )
    txs = [tx for tx in txs if (tx.get("transactionCode") or "").upper() in allowed_codes]
    txs.sort(key=lambda x: (x.get("transactionDate") or "", x.get("value") or 0), reverse=True)
    return txs


@app.get("/api/company/{ticker}")
def company_detail(
    ticker: str,
    lookback_days: int = Query(180, ge=1, le=730),
    max_filings_per_company: int = Query(30, ge=1, le=100),
) -> Dict[str, Any]:
    ticker = ticker.upper().strip()
    match = next((item for item in UNIVERSE if item[0] == ticker), None)
    if not match:
        raise HTTPException(status_code=404, detail=f"Ticker {ticker} not in configured universe")

    txs = collect_universe_transactions(
        [match],
        lookback_days=lookback_days,
        max_filings_per_company=max_filings_per_company,
    )
    summary = summarize_transactions(txs)
    return {
        "summary": summary[0] if summary else {
            "ticker": ticker,
            "companyName": None,
            "buyValue": 0.0,
            "sellValue": 0.0,
            "buyShares": 0.0,
            "sellShares": 0.0,
            "numBuyers": 0,
            "numSellers": 0,
            "transactionCount": 0,
            "buyTransactionCount": 0,
            "sellTransactionCount": 0,
            "codesSeen": [],
            "hasBuySignal": False,
            "hasSellActivity": False,
        },
        "transactions": sorted(
            txs,
            key=lambda x: (x.get("transactionDate") or "", x.get("value") or 0),
            reverse=True,
        ),
    }