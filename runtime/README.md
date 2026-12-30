# Supervised Agency worker

The repository's specialists are role definitions, not running processes. This
runtime adds one durable worker that accepts approved draft jobs on demand.
Its two bounded roles are adapted from the agency's sales and evidence review
categories. It doesn't install or execute repository prompts or scripts.

## Start locally without a key

On a Linux or macOS computer with Python 3.11 or newer, from the repo root:

~~~sh
python3 -m venv .venv && . .venv/bin/activate
python3 -m pip install -r runtime/requirements.txt
python3 -m unittest discover -s runtime/tests -v
python3 -m runtime.worker submit example-01 sales-draft 'Fictional equipment records pilot'
python3 -m runtime.worker show example-01
~~~

Copy the displayed digest from the job you reviewed, and pass it to:

~~~sh
python3 -m runtime.worker review example-01 YOUR_EXACT_DIGEST approve
python3 -m runtime.worker run-once
python3 -m runtime.worker audit example-01
python3 -m runtime.worker show example-01
~~~

Offline mode records the executed check instead of generating an AI draft.
Change the example ID to run it again. Use `serve` instead of `run-once`
to wait for approved jobs. Ctrl+C or SIGTERM stops the worker gracefully.

## Private staging and launch checklist

1. **Host**: use one Linux host/account for a single trusted operator, not a
   public endpoint. Build from a reviewed commit. The supplied service assumes
   a root-owned checkout at `/opt/agency-agents`, a dedicated pre-created
   `agencyworker` service account and a host with systemd. Review the unit
   before installing it. It starts offline with Unix sockets only. Use the
   same service account and database path for the CLI.
2. **Offline acceptance**: on that host, test submit/review/execute, restart,
   verify the audit, verify watchdog recovery, and back up and restore a
   synthetic database using `backup NEW_FILE`. Inspect `status` and confirm
   the expected permissions on the state directory. Backups contain job data;
   keep them encrypted and limit access. Do not overwrite an active database.
3. **Controlled inference**: after authorization, bind a provider-approved
   model in both the submitted job (`--mode openai --model MODEL`) and the
   worker command (same flags). Use a dedicated API project and inject
   `OPENAI_API_KEY` from an approved secret store into the service; never put
   credentials in Git, job text, screenshots or the chat. For live service,
   give the reviewed unit override AF_INET/AF_INET6 for egress, restrict egress
   at the hosting layer, and leave inbound access closed. Use only synthetic
   data for the first approved canary. The request uses the
   [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create)
   with no tools and API response storage disabled. This does not mean
   provider-side processing or retention obligations do not exist.
4. **Costs and recovery**: default cap is 5 live requests per UTC day for this
   database, not a dollar cap or a cross-host limit. Choose one service cap and
   enforce actual spending at the account level. Timeouts or interrupted
   requests are quarantined, not retried. Review provider usage before
   resubmitting with a new ID. An operator can stop the unit, revoke the API
   credential, or roll back to the last approved code. Preserve the database.
5. **Release**: record the canary evidence, restore result and owner approval
   before using any live business data. Use non-sensitive text only until data
   handling is reviewed. This single-operator design is not a multi-user app:
   it has no separate reviewer identities, tamper-proof audit, dashboard
   integration, voice, or customer communication. Never expose it directly.
   For multiple operators add SSO, individual identities/roles, separate
   access controls, and appropriate storage before rollout.

No real provider is used in the test suite, and the service unit is a deployment
template, not proof it has been installed.

## Built-in tools and verification routine

For a real offline result, submit a JSON object as the task (the fields are data,
not commands). Both tools require review before execution, and neither sends
anything or verifies physical operation.

~~~sh
python3 -m runtime.worker submit intake-02 sales-draft '{"offer":"Equipment records","scope":"One site"}'
python3 -m runtime.worker submit evidence-02 evidence-review '{"required":["location","photo"],"observed":["photo","photo"]}'
python3 -m runtime.routine
~~~

`sales-draft` accepts `offer`, `scope`, `deliverable`, and `authorization` and
returns a draft with missing intake questions. `evidence-review` checks the
supplied `required` and `observed` label lists for gaps, duplicate uploads,
and unexpected labels. The routine automatically approves **only its two fixed
fictional fixtures** and checks the persisted audit trail and tool outputs.
No credentials are required. A nonzero exit means a check failed.

## First-customer pipeline

`runtime.pipeline` runs one paid equipment-records job through named roles:

| Step | Role | Owner approval |
|---|---|---|
| qualify | leads | |
| offer | offer-builder | yes |
| acceptance | sales | |
| intake | project-planner | |
| register | delivery | |
| qa | qa | |
| invoice | finance | yes |
| payment | finance | |
| release | delivery | yes |
| delivery | delivery | |
| reconcile | finance | |
| followup | customer-success | |

`ai-manager` opens, corrects and closes jobs. If the approved offer says
`before_work`, invoice and payment come before intake.

Rehearse a whole fictional job, with no network or credentials:

~~~sh
python3 -m runtime.rehearsal
~~~

For a real job, the owner first grants each role its capabilities, listed in
`roles.json`. The router then says who acts next and what input they need:

~~~sh
python3 -m runtime.pipeline grant ai-manager opportunity.manage
python3 -m runtime.pipeline open JOB_ID THREAD_ID 'Business name' --sent-ref SENT_MESSAGE_ID
python3 -m runtime.pipeline worklist
python3 -m runtime.pipeline run JOB_ID qualify leads --data ~/.local/state/agency-worker/qualify.json
python3 -m runtime.pipeline approve JOB_ID offer EXACT_DIGEST
~~~

What it enforces:

- Each step runs only in order, by its own role, with a granted capability.
- An approval covers one exact draft. Changing an earlier step makes it stale.
- One receipt proves one event. An outreach message can't count as a reply.
- Fictional and real evidence can't mix, and fictional money is never revenue.
- Payment must equal the approved invoice. Delivery must match the approved
  recipient and the exact package that passed QA.
- Unknown values are listed, not guessed. Values that look like passwords or
  entry codes are withheld. This is a pattern check, so review the files too.

### Customer files

Intake accepts CSV, Excel (`.xlsx`, `.xlsm`) and PDF, up to 1 MB each, and one
job can mix them. Excel and PDF need `runtime/requirements.txt` and
Python 3.11 or newer; CSV needs neither.

- **Excel**: reads every visible sheet that has a row with known column names.
  The register's `source_row` looks like `Equipment!5`.
- **PDF**: reads tables with ruled cells and typed text, including tables that
  continue on the next page. `source_row` looks like `page 1 table 1 row 5`.

The register says `UNKNOWN`, and the missing-information list says why, when a
value can't be read for certain. Examples are formulas with no saved result,
Excel errors, number formats that hide part of a value, merged cells, text that runs over a cell
border, and serial numbers or dates that wrap onto a second line. Hidden sheets,
scanned pages, tables without ruled lines and text outside a table are listed
too, not read. A file set with no readable table at all is refused. Comments,
drawings and pictures inside Excel files aren't read or listed.

QA reads the original again with different code (`originals.py`), so a reading
mistake shows up as a difference. If QA keeps failing on a PDF, the two readings
disagree: ask the customer for a spreadsheet.

Limits: it doesn't send mail, issue invoices, charge cards or call a model.
It records receipt IDs that a person or an authorized tool supplies, and can't
confirm them with the provider. CSV files must be comma-separated UTF-8 with a
header row. Old `.xls` and password-protected files must be saved again first.
Anyone with access to
the host account can approve, so run it only as the owner. The ledger check
detects edits to recorded history. It doesn't detect removal of the newest
entries, edits to other tables, or a rewrite of the whole file.

Customer files and the database stay under `~/.local/state/agency-worker`. Keep
the JSON input files there too, not in this checkout.
**Never commit them: this repository is public.**
