"""Persist decisions and apply approved changes with a resumable write path."""
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from matching import PROFILE, SNAPSHOT, billing_present, phone, protected, same_facility
from sources import SourceError


def serialize(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(serialize(value).encode()).hexdigest()


class StaleProposal(SourceError):
    pass


class Review:
    def __init__(self, path, workspace):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.workspace = workspace
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS proposals (
                    id TEXT PRIMARY KEY,
                    body TEXT NOT NULL,
                    state TEXT NOT NULL,
                    marker_target TEXT,
                    error TEXT,
                    decided_at TEXT
                );
            """)
            db.execute("INSERT OR IGNORE INTO settings VALUES ('workspace', ?)", (workspace,))
            if db.execute("SELECT value FROM settings WHERE name='workspace'").fetchone()[0] != workspace:
                raise SourceError("Review database belongs to a different CRM workspace")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=45)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def replace_pending(self, items, report):
        ids = []
        with self.transaction() as db:
            for item in items:
                identity = {key: item.get(key) for key in (
                    "kind", "account", "location", "fields", "alternatives", "survivor",
                )}
                proposal_id = digest(identity)
                ids.append(proposal_id)
                db.execute("""
                    INSERT INTO proposals (id, body, state)
                    VALUES (?, ?, 'pending')
                    ON CONFLICT (id) DO UPDATE SET body=excluded.body, state='pending', error=NULL
                    WHERE proposals.state IN ('pending', 'superseded')
                """, (proposal_id, serialize(item)))
            # Approved creates may have landed before their API response arrived. Leave the
            # original in the queue for recovery and suppress any conflicting new action.
            reserved = db.execute("""
                SELECT id, body FROM proposals WHERE state IN ('approved', 'retry')
            """).fetchall()
            held = {self.target(json.loads(row["body"])) for row in reserved}
            pending = db.execute("SELECT id, body FROM proposals WHERE state='pending'").fetchall()
            for row in pending:
                if row["id"] not in ids or self.target(json.loads(row["body"])) in held:
                    db.execute("UPDATE proposals SET state='superseded' WHERE id=?", (row["id"],))
            db.execute("INSERT OR REPLACE INTO settings VALUES ('report', ?)", (serialize(report),))

    @staticmethod
    def target(item):
        location = item["location"]
        account = item["account"]
        return location["url"] if location else account["id"]

    def list(self):
        with self.transaction() as db:
            rows = db.execute("SELECT * FROM proposals WHERE state != 'superseded' ORDER BY rowid").fetchall()
            return [{**dict(row), **json.loads(row["body"])} for row in rows]

    def report(self):
        with self.transaction() as db:
            row = db.execute("SELECT value FROM settings WHERE name='report'").fetchone()
            return json.loads(row[0]) if row else []

    def decide(self, proposal_id, decision, crm):
        if decision not in {"approve", "reject", "retry"}:
            raise SourceError("Unknown decision")
        with self.transaction() as db:
            row = db.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
            if row is None:
                raise SourceError("Proposal not found")
            body = json.loads(row["body"])
            if decision == "reject" and row["state"] == "pending":
                db.execute("UPDATE proposals SET state='rejected', decided_at=CURRENT_TIMESTAMP WHERE id=?",
                           (proposal_id,))
                return
            if decision == "approve" and row["state"] == "pending" and body["fields"]:
                db.execute("UPDATE proposals SET state='approved', decided_at=CURRENT_TIMESTAMP WHERE id=?",
                           (proposal_id,))
            elif decision != "retry" or row["state"] not in {"approved", "retry"}:
                raise SourceError("This proposal cannot be actioned")
        # Commit the human decision before making a remote write, then serialize all applies.
        with self.transaction() as db:
            row = db.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
            if row["state"] not in {"approved", "retry"}:
                return
            try:
                self.apply(db, proposal_id, body, crm)
            except StaleProposal as exc:
                db.execute("UPDATE proposals SET state='stale', error=? WHERE id=?", (str(exc), proposal_id))
            except SourceError as exc:
                db.execute("UPDATE proposals SET state='retry', error=? WHERE id=?", (str(exc), proposal_id))
            else:
                db.execute("UPDATE proposals SET state='applied', error=NULL WHERE id=?", (proposal_id,))

    def apply(self, db, proposal_id, item, crm):
        kind, fields, before = item["kind"], item["fields"], item["account"]
        if kind == "create":
            self.create_once(db, proposal_id, item, crm)
            return
        current = crm.get(before["id"])
        if kind == "chow":
            if current.get("chow_current_account"):
                successor = crm.get(current["chow_current_account"])
                if all(successor.get(key) == fields[key] for key in (*PROFILE, "parent_id")):
                    return
                raise StaleProposal("Original account points to a different successor.")
            self.verify_snapshot(current, before)
            if not protected(current):
                raise StaleProposal("Billing no longer requires a successor. Run the pipeline again.")
            target_id = self.create_once(db, proposal_id, item, crm)
            current = crm.get(before["id"])
            if current.get("chow_current_account") == target_id:
                return
            self.verify_snapshot(current, before)
            crm.patch(before["id"], {"chow_current_account": target_id})
            if crm.get(before["id"]).get("chow_current_account") != target_id:
                raise SourceError("CRM did not confirm the ownership link.")
            return
        if all(current.get(field) == value for field, value in fields.items()):
            return
        self.verify_snapshot(current, before)
        if "phone" in fields and phone(current.get("phone")) != phone(before.get("phone")):
            raise StaleProposal("The CRM phone changed since review. Scan again before applying.")
        if kind == "reparent" and protected(current):
            raise StaleProposal("The direct reparent is no longer valid under the billing rule. Run again.")
        if kind == "duplicate":
            survivor = crm.get(fields["duplicate_of_account"])
            if billing_present(current) or not same_facility(current, survivor):
                raise StaleProposal("Duplicate or survivor no longer meets the evidence threshold.")
            if survivor.get("status") == "Inactive" or survivor.get("duplicate_of_account") or survivor.get("chow_current_account"):
                raise StaleProposal("The proposed survivor is no longer the current facility account.")
        crm.patch(before["id"], fields)
        updated = crm.get(before["id"])
        if not all(updated.get(field) == value for field, value in fields.items()):
            raise SourceError("CRM did not confirm every requested field.")

    @staticmethod
    def verify_snapshot(current, before):
        changed = [field for field in (*SNAPSHOT, "care_type")
                   if field in before and current.get(field) != before[field]]
        if changed:
            raise StaleProposal("CRM fields changed since review: " + ", ".join(changed) + ". Run again.")

    def create_once(self, db, proposal_id, item, crm):
        fields = item["fields"]
        marker = f"Bellhaven reconciliation reference {proposal_id[:20]}"
        rows = crm.accounts()
        marked = [account for account in rows if marker in (account.get("note") or "")]
        stored_target = db.execute("SELECT marker_target FROM proposals WHERE id=?", (proposal_id,)).fetchone()[0]
        if stored_target:
            marked = [crm.get(stored_target)]
        if len(marked) > 1:
            raise StaleProposal("Multiple accounts share the reference. Investigate before retrying.")
        if marked:
            existing = marked[0]
            if not all(existing.get(key) == fields[key] for key in (*PROFILE, "parent_id")):
                raise StaleProposal("The created account has changed. Investigate before retrying.")
            if fields.get("care_type") and existing.get("care_type") != fields["care_type"]:
                raise StaleProposal("The created account's care type differs. Scan again to review it separately.")
            return existing["id"]
        original_id = (item["account"] or {}).get("id")
        for account in rows:
            if account["id"] != original_id and not account.get("duplicate_of_account") and (
                same_facility(fields, account) or
                all(account.get(key) == fields[key] for key in ("name", "city", "state"))
            ):
                if item["kind"] == "create" or account.get("parent_id") == fields["parent_id"]:
                    raise StaleProposal("A matching account appeared since review. Run the pipeline again.")
        note = marker
        if original_id:
            note = f"Change of ownership from {original_id}. {note}"
        created = crm.create({**fields, "note": note})
        account_id = created.get("id") if isinstance(created, dict) else None
        if not account_id:
            raise SourceError("CRM creation response omitted the ID. Retry to check the reference.")
        db.execute("UPDATE proposals SET marker_target=? WHERE id=?", (account_id, proposal_id))
        actual = crm.get(account_id)
        if not all(actual.get(key) == value for key, value in fields.items()):
            raise SourceError("CRM did not confirm the account fields.")
        return account_id
