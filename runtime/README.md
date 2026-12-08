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
