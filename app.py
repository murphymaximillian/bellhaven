"""Run the read-only pipeline or open the local review application."""
import argparse
import getpass
import hmac
import os
import re
import secrets
import sys
from collections import Counter
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from matching import find_parent, plan
from review import Review, digest
from sources import CRM, SITE, SourceError, scrape

LABELS = {
    "create": "Create account", "update": "Update details", "reparent": "Change parent",
    "chow": "Change of ownership", "duplicate": "Mark duplicate", "unlisted": "Flag for review",
    "ambiguous": "Investigate",
}
NAMES = {
    "id": "Account ID", "zip": "ZIP", "parent_id": "Parent account",
    "outstanding_ar": "Outstanding AR", "lifetime_revenue": "Lifetime revenue",
    "chow_current_account": "Ownership successor", "duplicate_of_account": "Duplicate of",
}
HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bellhaven CRM review</title><link rel="stylesheet" href="/style.css"></head>
<body><main><header><p>Bellhaven Senior Living</p><h1>CRM review queue</h1></header>{content}</main></body></html>"""


def h(value):
    return escape(str(value) if value is not None and value != "" else "—")


def label(field):
    return NAMES.get(field, field.replace("_", " ").capitalize())


def address(record):
    return ", ".join(str(record.get(key)) for key in ("street", "city", "state", "zip") if record.get(key))


def card(item, csrf):
    location, account, fields = item["location"], item["account"], item["fields"]
    kind, state = item["kind"], item["state"]
    site = "<p>No matching published location.</p>"
    if location:
        site = (f'<p><a href="{h(location["url"])}" target="_blank" rel="noreferrer">{h(location["name"])}</a>'
                f'</p><p>{h(address(location))}</p><p>{h(", ".join(location["care"]))}</p>'
                f'<p class="muted">Found on {h(location["discovery"]).lower()}</p>')
    current = "<p>No matching account.</p>"
    if account:
        current = (f'<p><strong>{h(account["name"])}</strong> <span class="muted">{h(account["status"])}</span></p>'
                   f'<p>{h(address(account))}</p><p class="muted">{h(account["id"])}</p>'
                   f'<p>Parent <strong>{h(account["parent_id"])}</strong></p>'
                   f'<p>Lifetime revenue <strong>{h(account["lifetime_revenue"])}</strong>'
                   f' · Outstanding AR <strong>{h(account["outstanding_ar"])}</strong></p>')
    changes = []
    for key, value in fields.items():
        before = (account or {}).get(key) if kind not in {"create", "chow"} else None
        if key == "parent_id" and item.get("parent_name"):
            value = f'{item["parent_name"]} ({value})'
        changes.append(f'<tr><th scope="row">{h(label(key))}</th><td>{h(before)}</td><td>{h(value)}</td></tr>')
    table = (
        '<table><thead><tr><th scope="col">Field</th><th scope="col">Current</th>'
        '<th scope="col">Proposed</th></tr></thead><tbody>' + "".join(changes) + "</tbody></table>"
        if changes else "<p>Investigate this match before making a CRM change.</p>"
    )
    if kind == "chow":
        table = ('<p>Create a successor under Bellhaven and link it from the original. '
                 'The original account keeps its current parent and billing history.</p>' + table)
    if item.get("survivor"):
        survivor = item["survivor"]
        table = f'<p>Keep <strong>{h(survivor["name"])}</strong> ({h(survivor["id"])}).</p>' + table
    alternatives = "".join(
        f'<li>{h(other["name"])} · {h(address(other))} · {h(other["id"])}</li>'
        for other in item.get("alternatives", [])
    )
    if alternatives:
        alternatives = "<h3>Candidate accounts</h3><ul>" + alternatives + "</ul>"
    reasons = "".join(f"<li>{h(reason)}</li>" for reason in item["evidence"])
    warning = f'<p class="notice">{h(item["error"])}</p>' if item.get("error") else ""
    actions = ""
    if state == "pending":
        if changes:
            actions = '<button name="decision" value="approve">Approve and apply</button>'
        actions += '<button class="quiet" name="decision" value="reject">Reject</button>'
    elif state in {"approved", "retry"}:
        actions = '<button name="decision" value="retry">Resume approved change</button>'
    if actions:
        actions = (
            f'<form method="post" action="/decision"><input type="hidden" name="csrf" value="{csrf}">'
            f'<input type="hidden" name="id" value="{item["id"]}">{actions}</form>'
        )
    return (
        f'<article id="p-{item["id"]}"><div class="card-heading"><div><span class="pill">{h(LABELS[kind])}</span>'
        f'<h2>{h(item["title"])}</h2></div><span class="state">{h(state.capitalize())}</span></div>'
        f'<div class="compare"><section><h3>Website</h3>{site}</section>'
        f'<section><h3>CRM account</h3>{current}</section></div>'
        f'<h3>Evidence</h3><ul>{reasons}</ul>{alternatives}'
        f'<h3>Proposed change</h3>{table}{warning}{actions}</article>'
    )


STYLE_PATH = Path(__file__).with_name("style.css")


def handler(review, crm, port):
    csrf = secrets.token_urlsafe(32)
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def send_body(self, body, code=200, content_type="text/html; charset=utf-8"):
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'self'; form-action 'self'; "
                             "base-uri 'none'; frame-ancestors 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.headers.get("Host") not in allowed_hosts:
                self.send_error(403)
                return
            path = urlsplit(self.path)
            if path.path == "/style.css":
                self.send_body(STYLE_PATH.read_text(), content_type="text/css; charset=utf-8")
                return
            if path.path != "/":
                self.send_error(404)
                return
            query = parse_qs(path.query)
            view = query.get("view", ["open"])[0]
            rows = review.list()
            report = review.report()
            waiting = {"pending", "approved", "retry"}
            open_count = sum(row["state"] in waiting for row in rows)
            counts = Counter(row["state"] for row in rows)
            filters = [("open", f"Open ({open_count})"), ("history", f"History ({len(rows) - open_count})"),
                       ("matches", f"Website matches ({len(report)})")]
            nav = "".join(
                f'<a href="/?view={key}"{(" aria-current=page" if key == view else "")}>{h(name)}</a>'
                for key, name in filters
            )
            message = query.get("message", [""])[0]
            notice = f'<p class="notice" role="status">{h(message)}</p>' if message else ""
            if view == "matches":
                entries = "".join(f'<tr><th scope="row">{h(name)}</th><td>{h(LABELS.get(result, result))}</td></tr>'
                                  for name, result in report)
                body = ("<article><h2>Location matching results</h2><table><thead><tr>"
                        "<th scope='col'>Location</th><th scope='col'>Result</th></tr></thead><tbody>"
                        + entries + "</tbody></table></article>") if entries else ""
            else:
                selected = [row for row in rows if (row["state"] in waiting) == (view != "history")]
                body = "".join(card(row, csrf) for row in selected)
            summary = (f'<p class="summary"><strong>{len(report)}</strong> website locations · '
                       f'<strong>{counts["applied"]}</strong> applied · '
                       f'<strong>{counts["rejected"]}</strong> rejected</p>')
            empty = "<p>There are no items in this view. Run the pipeline to refresh the queue.</p>"
            self.send_body(HTML.format(content=f'{summary}<nav aria-label="Queue views">{nav}</nav>{notice}{body or empty}'))

        def do_POST(self):
            if self.path != "/decision" or self.headers.get("Host") not in allowed_hosts:
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 2048:
                    raise ValueError
                form = parse_qs(self.rfile.read(length).decode(), max_num_fields=3)
                signature = form.get("csrf", [""])[0]
                if not hmac.compare_digest(signature, csrf):
                    self.send_error(403)
                    return
                proposal_id, decision = form["id"][0], form["decision"][0]
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            try:
                review.decide(proposal_id, decision, crm)
                proposal = next(row for row in review.list() if row["id"] == proposal_id)
                state = proposal["state"]
                target = "open" if state in {"retry", "approved"} else "history"
                message = {
                    "retry": "Approval saved. The CRM change needs a retry.",
                    "stale": "The evidence changed. Run the pipeline again.",
                    "applied": "Approved change verified in the CRM.",
                    "rejected": "Proposal rejected. The decision is recorded.",
                }.get(state, "Decision recorded.")
            except SourceError as exc:
                target, message = "open", str(exc)
            self.send_response(303)
            self.send_header("Location", "/?" + urlencode({"view": target, "message": message}))
            self.end_headers()

        def log_message(self, format, *args):
            # Keep account and proposal details out of the HTTP access log.
            return

    return Handler


def run_pipeline(review, crm):
    locations = scrape()
    accounts = crm.accounts()
    if not accounts:
        raise SourceError("The CRM snapshot is empty.")
    parent = find_parent(accounts)
    findings, report = plan(locations, accounts, parent)
    review.replace_pending(findings, report)
    states = Counter(row["state"] for row in review.list())
    print(f"{len(locations)} website locations · {len(accounts)} CRM accounts · {states['pending']} pending")
    for name, result in report:
        print(f"{name}: {LABELS.get(result, result)}")
    return findings, report


def start_token():
    value = getpass.getpass("Paste the Clipboard API token or assessment welcome link, then press Enter: ")
    token = r"bh_[A-Za-z0-9_-]+"
    pasted = re.fullmatch(token, value.strip().strip("<>\"'"))
    link = re.search(re.escape(SITE) + r"/welcome/(" + token + ")", value.replace(r"\:", ":"))
    bearer = re.search(r"\bAuthorization:\s*Bearer\s+(" + token + ")", value, re.IGNORECASE)
    if pasted:
        return pasted[0]
    if link or bearer:
        return (link or bearer)[1]
    raise SourceError("Use the personal token on the assessment welcome page, or paste the welcome link itself.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("start", "run", "review"))
    parser.add_argument("--db", default=os.environ.get("BELLHAVEN_DB", "data/review.sqlite3"))
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    try:
        token = os.environ.get("BELLHAVEN_TOKEN", "").strip()
        if args.command == "start" and not token:
            token = start_token()
        crm = CRM(token)
        review = Review(args.db, digest(token))
        if args.command in {"start", "run"}:
            run_pipeline(review, crm)
        if args.command in {"start", "review"}:
            with HTTPServer(("127.0.0.1", args.port), handler(review, crm, args.port)) as server:
                print(f"Review queue: http://127.0.0.1:{args.port}", flush=True)
                server.serve_forever()
    except (SourceError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
