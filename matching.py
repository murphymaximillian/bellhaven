"""Deterministic facility matching and proposal generation."""
import re
import unicodedata
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher

from sources import SourceError, clean

ADDRESS_WORDS = {
    "street": "st", "road": "rd", "avenue": "ave", "drive": "dr", "lane": "ln",
    "boulevard": "blvd", "court": "ct", "place": "pl", "highway": "hwy",
    "parkway": "pkwy", "circle": "cir", "terrace": "ter", "north": "n",
    "south": "s", "east": "e", "west": "w", "suite": "unit", "ste": "unit",
    "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw",
}
CARE_TYPES = {
    "assisted living": "Assisted Living",
    "memory support": "Memory Care",
    "short term rehabilitation nursing": "Skilled Nursing",
}
PROFILE = ("name", "street", "city", "state", "zip")
SNAPSHOT = (*PROFILE, "parent_id", "status", "note", "lifetime_revenue",
            "outstanding_ar", "duplicate_of_account", "chow_current_account")


def words(value):
    ascii_text = unicodedata.normalize("NFKD", clean(value)).encode("ascii", "ignore")
    return re.findall(r"[a-z0-9]+", ascii_text.decode().lower())


def norm(value):
    return " ".join(words(value))


def street(value):
    return " ".join(ADDRESS_WORDS.get(word, word) for word in words(value))


def name_key(value):
    return " ".join(word for word in words(value) if word not in {"the", "and"})


def phone(value):
    return re.sub(r"\D", "", str(value or ""))[-10:]


def postal(value):
    return clean(value)[:5]


def amount(record, field):
    value = record.get(field)
    if value is None or value == "":
        raise SourceError(f"Account {record.get('id')} has no {field}; verify billing before approval")
    try:
        money = Decimal(str(value).replace(",", "").replace("$", ""))
    except InvalidOperation as exc:
        raise SourceError(f"Account {record.get('id')} has invalid {field}") from exc
    if not money.is_finite():
        raise SourceError(f"Account {record.get('id')} has invalid {field}")
    return money


def protected(account):
    return amount(account, "lifetime_revenue") > 0 and amount(account, "outstanding_ar") > 0


def billing_present(account):
    try:
        return any(amount(account, field) != 0 for field in ("lifetime_revenue", "outstanding_ar"))
    except SourceError:
        return True


def snapshot(account):
    return {field: account.get(field) for field in ("id", *SNAPSHOT)}


def find_parent(accounts):
    names = {"bellhaven senior living", "bellhaven senior living parent account"}
    parents = [account for account in accounts if norm(account.get("name")) in names]
    if len(parents) != 1:
        raise SourceError(f"Expected one Bellhaven parent account, found {len(parents)}")
    return parents[0]


def match_evidence(location, account):
    same_state = norm(location["state"]) == norm(account.get("state"))
    same_city = norm(location["city"]) == norm(account.get("city"))
    same_zip = postal(location["zip"]) == postal(account.get("zip"))
    same_street = street(location["street"]) == street(account.get("street"))
    a_name, b_name = name_key(location["name"]), name_key(account.get("name"))
    exact_name = bool(a_name and a_name == b_name)
    similarity = SequenceMatcher(None, a_name, b_name, autojunk=False).ratio()
    number = phone(location.get("phone"))
    same_phone = len(number) == 10 and number == phone(account.get("phone"))
    if not same_state or not (same_city or same_zip or same_phone):
        return None

    physical = same_street and (same_zip or same_city)
    if physical:
        confidence = 85 + 13 * similarity + 2 * same_phone
    elif exact_name and ((same_zip and same_city) or same_phone):
        # A different populated address needs corroboration before a CRM edit.
        confidence = 86 if same_phone or not account.get("street") else 72
    elif same_phone and similarity >= 0.75:
        confidence = 83
    elif similarity >= 0.84 and (same_city or same_zip):
        confidence = 56 + 12 * similarity
    else:
        return None

    reasons = [
        label for check, label in (
            (physical, "Normalized street address matches"), (same_city, "City matches"),
            (same_zip, "ZIP matches"), (same_phone, "Phone matches"), (exact_name, "Name matches"),
        ) if check
    ]
    if not exact_name:
        reasons.append(f"Name similarity {similarity:.0%}")
    if not same_street and account.get("street"):
        reasons.append("Street address differs")
    return {
        "account": account, "score": round(confidence, 2), "reasons": reasons,
        "corroborated": exact_name or same_phone,
    }


def same_facility(left, right):
    """Conservative duplicate evidence between CRM records."""
    return (
        bool(street(left.get("street"))) and street(left.get("street")) == street(right.get("street"))
        and norm(left.get("state")) == norm(right.get("state"))
        and bool(postal(left.get("zip"))) and postal(left.get("zip")) == postal(right.get("zip"))
        and SequenceMatcher(None, name_key(left.get("name")), name_key(right.get("name"))).ratio() >= 0.80
    )


def proposed_note(account, reason):
    before = clean(account.get("note"))
    return f"{account['note'].rstrip()}\n{reason}" if before and reason not in before else (before or reason)


def proposal(kind, title, location, account, fields, evidence, **details):
    before = snapshot(account) if account else None
    if before is not None and kind in {"update", "reparent"}:
        before.update({field: account.get(field) for field in ("care_type", "phone") if field in fields})
    return {
        "kind": kind, "title": title, "location": location,
        "account": before, "fields": fields,
        "evidence": evidence, **details,
    }


def published_care_type(location):
    return next((CARE_TYPES[key] for care in location["care"] if (key := norm(care)) in CARE_TYPES), None)


def new_fields(location, parent):
    fields = {**{field: location[field] for field in PROFILE},
              "parent_id": parent["id"], "status": "Active"}
    if care := published_care_type(location):
        fields["care_type"] = care
    if len(phone(location.get("phone"))) == 10:
        fields["phone"] = location["phone"]
    return fields


def profile_changes(location, account):
    compare = {"name": name_key, "street": street, "city": norm, "state": norm, "zip": postal}
    fields = {field: location[field] for field in PROFILE
              if compare[field](account.get(field)) != compare[field](location[field])}
    if re.match(r"^p\s*o\s*box\b", norm(account.get("street"))):
        # A public physical address does not establish a replacement billing address.
        for field in ("street", "city", "state", "zip"):
            fields.pop(field, None)
    if not clean(account.get("care_type")) and (care := published_care_type(location)):
        fields["care_type"] = care
    if not clean(account.get("phone")) and len(phone(location.get("phone"))) == 10:
        fields["phone"] = location["phone"]
    return fields


def canonical_rank(candidate, parent_id, successor_ids):
    account = candidate["account"]
    return (
        account["id"] in successor_ids, account.get("status") != "Inactive",
        billing_present(account), account.get("parent_id") == parent_id,
        candidate["score"],
    )


def plan(locations, accounts, parent):
    active = [account for account in accounts if account["id"] != parent["id"]
              and not account.get("duplicate_of_account") and not account.get("chow_current_account")]
    successors = {account["chow_current_account"] for account in accounts if account.get("chow_current_account")}
    other_parents = {account.get("parent_id") for account in accounts if account.get("parent_id")}
    active = [account for account in active if account["id"] not in other_parents
              and "parent account" not in norm(account.get("name"))]
    candidates = {}
    strongest_site_evidence = defaultdict(list)
    for location in locations:
        matches = [match for account in active if (match := match_evidence(location, account))]
        matches.sort(key=lambda entry: (-entry["score"], entry["account"]["id"]))
        candidates[location["url"]] = matches
        for match in matches:
            if match["score"] >= 83:
                strongest_site_evidence[match["account"]["id"]].append(match["corroborated"])

    def shared(match):
        evidence = strongest_site_evidence[match["account"]["id"]]
        return (len(evidence) > 1 and
                (evidence.count(True) != 1 or not match["corroborated"]))

    findings = []
    covered = set()
    report = []
    parent_id = parent["id"]
    for location in locations:
        title = location["name"]
        matches = candidates[location["url"]]
        strong = [match for match in matches if match["score"] >= 83]
        if not matches:
            findings.append(proposal("create", title, location, None, new_fields(location, parent),
                                     ["No account matched the published location in the complete CRM snapshot."]))
            report.append((title, "Missing CRM account"))
            continue

        if not strong:
            covered.update(match["account"]["id"] for match in matches)
            top = matches[0]
            findings.append(proposal("ambiguous", title, location, top["account"], {}, top["reasons"],
                                     alternatives=[snapshot(match["account"]) for match in matches[:4]]))
            report.append((title, "Ambiguous"))
            continue

        primary = strong[0]
        rival = next((match for match in matches[1:]
                      if not same_facility(primary["account"], match["account"])
                      and (not primary["corroborated"] or match["corroborated"])
                      and primary["score"] - match["score"] < 6), None)
        if rival or shared(primary):
            covered.update(match["account"]["id"] for match in strong)
            findings.append(proposal("ambiguous", title, location, primary["account"], {},
                                     [*primary["reasons"], "Close or shared candidate needs investigation."],
                                     alternatives=[snapshot(match["account"]) for match in matches[:4]]))
            report.append((title, "Ambiguous"))
            continue

        cluster = [primary, *(match for match in strong[1:]
                   if not shared(match)
                   and same_facility(primary["account"], match["account"]))]
        winner = max(cluster, key=lambda match: canonical_rank(match, parent_id, successors))
        account = winner["account"]
        covered.update(match["account"]["id"] for match in cluster)
        fields = profile_changes(location, account)
        if account.get("status") == "Inactive":
            fields["status"] = "Active"
        kind = "update"
        if account.get("parent_id") != parent_id:
            fields["parent_id"] = parent_id
            kind = "reparent"
            try:
                if protected(account):
                    kind = "chow"
                    fields = new_fields(location, parent)
            except SourceError:
                kind = "ambiguous"
                fields = {}
        if fields or kind == "ambiguous":
            evidence = list(winner["reasons"])
            if "care_type" in fields:
                evidence.append(f"Published care offering maps to {fields['care_type']} in the CRM.")
            if "phone" in fields:
                evidence.append("The website publishes this facility phone number.")
            if kind == "chow":
                evidence.append("Revenue history and outstanding AR require a successor account.")
            if kind == "ambiguous":
                evidence.append("Billing fields could not be verified.")
            findings.append(proposal(kind, title, location, account, fields, evidence,
                                     parent_name=parent["name"]))
        report.append((title, kind if fields or kind == "ambiguous" else "Confident match"))

        for match in cluster:
            duplicate = match["account"]
            if duplicate["id"] == account["id"]:
                continue
            reasons = [*match["reasons"], "Same normalized address and similar name as the survivor."]
            if billing_present(duplicate) or duplicate["id"] in successors or kind in {"chow", "ambiguous"}:
                findings.append(proposal("ambiguous", duplicate["name"], location, duplicate, {},
                                         [*reasons, "Check billing or resolve the survivor first."],
                                         alternatives=[snapshot(account)]))
                continue
            fields = {
                "status": "Inactive", "duplicate_of_account": account["id"],
                "note": proposed_note(duplicate, "Duplicate of facility account " + account["id"] + "."),
            }
            findings.append(proposal("duplicate", duplicate["name"], location, duplicate, fields,
                                     reasons, survivor=snapshot(account)))

    for account in active:
        if account.get("parent_id") != parent_id or account["id"] in covered:
            continue
        if account.get("status") in {"Inactive", "Needs Review"}:
            continue
        note = "Absent from the Bellhaven directory and homepage during a complete website crawl. Verify affiliation."
        findings.append(proposal(
            "unlisted", account["name"], None, account,
            {"status": "Needs Review", "note": proposed_note(account, note)},
            ["The account is under Bellhaven and no current published location matched it."],
        ))

    return findings, report
