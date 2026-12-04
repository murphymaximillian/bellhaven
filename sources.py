"""Read Bellhaven's published locations and access its CRM API."""
import json
import re
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

SITE = "https://analyst-assessment-production.up.railway.app"
ACCOUNT_FIELDS = {
    "id": "account_id", "street": "billing_street", "city": "billing_city",
    "state": "billing_state", "zip": "billing_zip",
}


class SourceError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(url, *, method="GET", token=None, body=None):
    headers = {"User-Agent": "Bellhaven-Reconciliation/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, json.dumps(body).encode() if body is not None else None,
                  headers, method=method)
    try:
        with build_opener(NoRedirect()).open(req, timeout=15) as response:
            return response.read().decode("utf-8")
    except HTTPError as exc:
        raise SourceError(f"{method} {urlsplit(url).path}: HTTP {exc.code}") from exc
    except (URLError, TimeoutError) as exc:
        raise SourceError(f"{method} {urlsplit(url).path}: {exc.reason if isinstance(exc, URLError) else exc}") from exc


def clean(value):
    return " ".join(str(value or "").split())


class Page(HTMLParser):
    """Read links, the heading, and labeled definition-list fields."""

    def __init__(self, html):
        super().__init__()
        self.links = set()
        self.text = []
        self.heading = []
        self.fields = {}
        self.parts = None
        self.label = ""
        self.tag = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.add(href)
        if tag in {"h1", "dt", "dd"}:
            self.tag = tag
            self.parts = [""]
        elif self.tag == "dd" and tag in {"br", "span"} and clean(self.parts[-1]):
            self.parts.append("")

    def handle_data(self, data):
        self.text.append(data)
        if self.parts is not None:
            self.parts[-1] += data

    def handle_endtag(self, tag):
        if tag != self.tag:
            return
        parts = [part for value in self.parts if (part := clean(value))]
        if tag == "h1":
            self.heading = parts
        elif tag == "dt":
            self.label = clean(" ".join(parts)).casefold()
        else:
            self.fields[self.label] = parts
        self.tag = self.parts = None


def scrape(site=SITE, fetch=request):
    home, directory = site + "/", site + "/communities"
    queue = [directory, home]
    visited, detail, catalog = set(), set(), set()
    expected = None

    while queue:
        url = queue.pop(0)
        if url in visited:
            continue
        if len(visited) >= 100:
            raise SourceError("Unexpected number of directory pages")
        visited.add(url)
        page = Page(fetch(url))
        origin = urlsplit(site)
        is_directory = urlsplit(url).path == "/communities"
        if is_directory:
            count = re.search(r"([\d,]+)\s+communities listed", " ".join(page.text))
            if count:
                current_count = int(count[1].replace(",", ""))
                if expected is not None and current_count != expected:
                    raise SourceError("Directory count changed during scrape")
                expected = current_count
        for href in sorted(page.links):
            target = urlsplit(urljoin(url, href))
            if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
                continue
            if re.fullmatch(r"/communities/[^/]+/?", target.path):
                canonical = site + target.path.rstrip("/")
                detail.add(canonical)
                if is_directory:
                    catalog.add(canonical)
            elif target.path == "/communities" and re.fullmatch(r"page=\d+", target.query):
                queue.append(directory + "?" + target.query)

    if not detail or expected is None or len(catalog) != expected:
        raise SourceError(f"Incomplete directory: read {len(catalog)} of {expected} listed locations")

    locations = []
    for url in sorted(detail):
        page = Page(fetch(url))
        address = page.fields.get("address", [])
        care = page.fields.get("care offerings", [])
        locality = re.fullmatch(r"(.+),\s*([A-Z]{2})\s+(\d{5}(?:-\d{4})?)",
                                address[-1]) if len(address) >= 2 else None
        if not page.heading or not locality or not care:
            raise SourceError(f"Incomplete facility details at {urlsplit(url).path}")
        city, state, zip_code = locality.groups()
        locations.append({
            "name": page.heading[0], "street": ", ".join(address[:-1]), "city": city,
            "state": state, "zip": zip_code, "care": care, "url": url,
            "phone": next(iter(page.fields.get("phone", [])), ""),
            "discovery": "Directory" if url in catalog else "Homepage",
        })
    return locations


class CRM:
    def __init__(self, token, base=SITE + "/api/v1"):
        if not token:
            raise SourceError("Set BELLHAVEN_TOKEN to the bearer token from the assessment")
        self.token = token
        self.base = base.rstrip("/")

    def call(self, path, *, method="GET", body=None):
        raw = request(self.base + path, method=method, token=self.token, body=body)
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise SourceError("CRM returned an invalid JSON response") from exc

    def accounts(self):
        accounts = []
        seen = set()
        size = 50
        for page in range(1, 101):
            result = self.call("/accounts?" + urlencode({"page": page, "page_size": size}))
            rows = result
            if isinstance(result, dict):
                rows = next((result[k] for k in ("items", "accounts", "results", "records", "data")
                             if isinstance(result.get(k), list)), None)
            if not isinstance(rows, list):
                raise SourceError("Unrecognized CRM list response")
            for row in rows:
                row = self.account_fields(row)
                account_id = row.get("id")
                if not account_id or account_id in seen:
                    raise SourceError("CRM pagination repeated or omitted an account ID")
                seen.add(account_id)
                accounts.append(row)
            total = result.get("total", result.get("total_count")) if isinstance(result, dict) else None
            if isinstance(total, int):
                if len(accounts) == total:
                    return accounts
                if not rows or len(accounts) > total:
                    raise SourceError("Incomplete CRM pagination")
            elif len(rows) < size:
                return accounts
        raise SourceError("CRM pagination exceeded 100 pages")

    @staticmethod
    def account_fields(result):
        if isinstance(result, dict) and isinstance(result.get("data"), dict):
            result = result["data"]
        if not isinstance(result, dict):
            raise SourceError("CRM returned an invalid account record")
        account = dict(result)
        for local, remote in ACCOUNT_FIELDS.items():
            if remote in result:
                account[local] = result[remote]
        return account

    @staticmethod
    def write_fields(fields):
        return {ACCOUNT_FIELDS.get(key, key): value for key, value in fields.items()}

    def get(self, account_id):
        return self.account_fields(self.call("/accounts/" + quote(account_id, safe="")))

    def create(self, fields):
        return self.account_fields(self.call("/accounts", method="POST", body=self.write_fields(fields)))

    def patch(self, account_id, fields):
        return self.call("/accounts/" + quote(account_id, safe=""), method="PATCH", body=self.write_fields(fields))
