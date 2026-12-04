# Bellhaven CRM reconciliation

A daily, read-only comparison of Bellhaven’s published communities with the CRM. The local review app shows the evidence and applies changes after approval. Python 3.10 or newer is the only dependency.

## Run locally

From the repository root, run this command. When prompted, paste either the personal API token or the assessment welcome link and press Enter. Terminal hides your input. The token stays out of command history, the repository, and the review database.

```sh
python3 app.py start
```

Open [the review queue](http://127.0.0.1:8765) after Terminal prints the review URL. To refresh interactively, stop the app with Ctrl+C and run it again. For unattended use, set `BELLHAVEN_TOKEN` and use `python3 app.py run` for the pipeline or `python3 app.py review` for the review server. The default database is `data/review.sqlite3`. All commands accept `--db` for another location. Keep the same database for daily scans and the review app so decisions carry over.

Run `python3 -m unittest -v` for the tests. They use controlled CRM responses and never contact the assessment or write to its CRM.

## How matching works

- Follow the entire directory and check the homepage for separately featured details. Deduplicate detail URLs, compare the directory count to the locations discovered there, and require a usable address and care offerings from every detail page. A failed or incomplete crawl leaves the previous queue intact.
- Read the entire CRM before resolving the unique Bellhaven parent. Compare state, normalized street, city, ZIP, phone, and name. An address match in the same geography carries the most weight. Name and phone help differentiate records and flag close calls. Weak or conflicting evidence has no approval action.
- A confident match can be clean, need a profile update, or need a parent change. A missing match can lead to a new account. For duplicate candidates, prefer the current successor, an active account, and the account with billing history. Mark a sufficiently supported losing copy Inactive and link it to the survivor. An unmatched child goes to Needs Review with an explanatory note because website absence alone gives no reliable new owner or closure date.
- Before applying a reviewed change, re-read the CRM account and check for changed evidence. A parent change with positive lifetime revenue and positive outstanding AR creates a successor under Bellhaven and changes only the original account’s `chow_current_account` field. A stored reference on the successor lets a retry recover a successful creation after a lost response or failed link.
- Each proposal has a stable identity derived from its evidence and intended change. Approval and rejection persist in SQLite. Identical findings remain decided, stale pending findings leave the queue, and approved writes are checked against the CRM.

## Daily schedule

Copy the example in `schedule.cron` into the target machine’s crontab after replacing the checkout path. It runs the read-only pipeline at 6 a.m. in the machine’s local time. Set the token in a private `.env` file using shell syntax and restrict the file to the account running cron (`chmod 600 .env`). Keep the app and the job pointed at the same SQLite file.

SQLite serializes approvals from this app. It cannot lock other CRM clients. The sandbox exposes no documented conditional writes or idempotency keys, so the app checks live state before writing and verifies the result afterwards. Next steps would include CRM-supported conditional writes, a work queue for investigating ambiguous matches, and historical source snapshots for monitoring ownership changes.

## Assessment walkthrough

1. Run the pipeline, open the queue, and look at the website, CRM, and evidence for each proposal.
2. In the recording, explain a clear match and a billing-sensitive or ambiguous case. Apply a justified correction and reject a proposal whose evidence does not support action. Open the affected record in the CRM browser to show the applied result. Capture the page content so the token in the address bar stays out of the video.
3. Review the remaining proposals and rerun the pipeline. Confirm the history shows your decisions and that the same items did not return to the open queue.
4. Include your honest time estimate and how you personally reviewed the results. ChatGPT wrote the initial implementation and fixture tests, including billing-rule cases, duplicate handling, reruns, and partial-write recovery.
