# Supervised Agency worker

The repository's specialists are role definitions, not running processes. This
runtime adds one durable worker that accepts approved draft jobs on demand.
Its two bounded roles are adapted from the agency's sales and evidence review
categories. It doesn't install or execute repository prompts or scripts.

## Start locally without a key

On a Linux or macOS computer with Python 3.10 or newer, from the repo root:

~~~sh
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

| Step | Roster role | Owner approval |
|---|---|---|
| qualify | lead-scorer | |
| offer | offer-builder | yes |
| acceptance | closer | |
| intake | kickoff | |
| register | project-planner | |
| qa | quality-check | |
| invoice | invoice | yes |
| payment | bank-matching | |
| release | handoff | yes |
| delivery | handoff | |
| reconcile | expenses | |
| followup | check-ins | |

These are 11 of the 60 roster roles in `roles.json`. `ai-manager` opens, corrects
and closes jobs; it coordinates and isn't one of the 60. If the approved offer
says `before_work`, invoice and payment come before intake.

Rehearse a whole fictional job, then one draft task for each of the 60 roles,
with no network or credentials:

~~~sh
python3 -m runtime.rehearsal
~~~

For a real job, the owner first sets a passphrase, before any agent uses the
database. It can be set only once, and granting, revoking, approving
and rejecting all ask for it. Never give it to an agent. The owner then grants
roles their capabilities, listed in `roles.json`. The router says who acts next
and what input they need:

~~~sh
python3 -m runtime.pipeline set-owner
python3 -m runtime.pipeline grant ai-manager lead-scorer offer-builder
python3 -m runtime.pipeline open JOB_ID THREAD_ID 'Business name' --sent-ref SENT_MESSAGE_ID
python3 -m runtime.pipeline worklist
python3 -m runtime.pipeline run JOB_ID qualify lead-scorer --data qualify.json
python3 -m runtime.pipeline approve JOB_ID offer EXACT_DIGEST
~~~

Once the owner approves an offer, invoice or release, `route JOB_ID` shows what a
person may now send: the text, or the package files and recipient. `show JOB_ID
STEP` prints any step's latest result. `backup NEW_FOLDER` copies the database
and customer files together. To restore, pass the copy with `--db`.

Source files can be CSV or Excel `.xlsx`. Excel files are converted to CSV and
the original is kept beside the copy. A workbook is refused, with the reason,
if converting it would mean guessing: several sheets with data, hidden or merged
cells, formulas without saved results, or number formats such as currency.

What it enforces:

- Only the passphrase holder can grant capabilities or approve drafts.
- Each step runs only in order, by its own role, with a granted capability.
- An approval covers one exact draft. Changing an earlier step makes it stale.
- One receipt proves one event. An outreach message can't count as a reply.
- Fictional and real evidence can't mix, and fictional money is never revenue.
- Payment must equal the approved invoice. Delivery must match the approved
  recipient and the exact package that passed QA.
- Unknown values are listed, not guessed. Values that look like passwords or
  entry codes are withheld. This is a pattern check, so review the files too.

Limits: it doesn't send mail, issue invoices, charge cards or call a model.
It records receipt IDs that a person or an authorized tool supplies, and can't
confirm them with the provider. The passphrase stops an agent approving through
these commands. It doesn't stop a program that can write to the database file
directly, so keep untrusted programs off that account. The ledger check detects
edits, but not a rewrite of the whole file.

## Draft desk for all 60 roles

`runtime.desk` routes work outside a paid job. `ai-manager` assigns a task, the
role submits a draft, a different role reviews it, and the owner decides:

~~~sh
python3 -m runtime.desk roles --department Sales
python3 -m runtime.desk assign TASK_ID call-brief 'Prepare the first call'
python3 -m runtime.desk submit TASK_ID call-brief --data draft.json
python3 -m runtime.desk review TASK_ID approval-desk DIGEST pass 'Claims checked'
python3 -m runtime.desk approve TASK_ID DIGEST
python3 -m runtime.desk tasks
~~~

The 49 roles outside the paid job also have standing workflows in
`playbooks.json`: offers, positioning, content, social, leads, sales,
job-updates, customer-care, finance and operations. Starting one assigns every
role in it, and each approved draft goes to the roles that build on it:

~~~sh
python3 -m runtime.pipeline grant Sales approval-desk
python3 -m runtime.desk start sales RUN_ID
python3 -m runtime.desk start customer-care RUN_ID --job JOB_ID
~~~

`grant` accepts a department name for all of its roles. `job-updates` can start
only after that job's acceptance, and `customer-care` only after its delivery.

`quality-check` reviews Delivery, Finance and `approval-desk` drafts;
`approval-desk` reviews the rest. With `--after OTHER_TASK`, a task waits for that
draft's approval and then receives it as input.

Each role has its own required fields in `roles.json`, and every draft must list
its unverified claims. The desk checks the shape, not whether a draft is good:
that is the reviewer's and owner's job. It doesn't write drafts, call a model,
send or publish.

Customer files and the database stay under `~/.local/state/agency-worker`.
**Never commit them: this repository is public.**
