# AWS runbook (owner only)

Sections 1 to 4 are one-time setup before the AWS stacks are built; 5 to 7 deploy and verify
them; 8 tears everything down. Claude Code works with the `pa-dev` profile, which can call
Bedrock and read, never deploy.
**Never paste keys, passwords or account ids into a chat.**

**Region: us-east-2.** The account's AWS Organization denies nearly every regional service outside
us-east-2 (checked 2026-11-22), so everything below uses it.

Placeholders (replace them; never create anything with these names): `ACCOUNT_ID` (12 digits:
top-right menu in the console), `PA_DEV_USER` (your **existing** IAM user behind the `pa-dev`
profile, the one with the active access key; `aws sts get-caller-identity --profile pa-dev`
prints its name at the end of the `Arn`).

---

## 1. A deploy profile only you can use, and read access for `pa-dev`

### 1a. Deploy with your own console sign-in (`aws login`)

**What this account allows (checked 2026-11-22).** This AWS account is a member of an AWS
Organization that someone else runs, and you open the console through a federated role,
`AccountFullAccessRole`, not as an IAM user. The organization's service control policy (SCP)
explicitly denies giving IAM users a console password (`iam:CreateLoginProfile`), and the console
offered no MFA option. So the two usual designs, a role guarded by MFA and a deploy user with a
console password, are both impossible here. (Earlier versions of this runbook tried both.)

**The setup.** `aws login` (AWS CLI 2.32 or later; this laptop has 2.38) opens the AWS sign-in
page in your browser. Once you sign in the way you normally open the console, it saves
short-lived credentials for that same role in one CLI profile. They rotate every 15 minutes and
expire within 12 hours. No IAM user, password or access key is created, and `pa-dev`'s keys
still can't deploy. Local permission settings (not in the repository) also deny `cdk deploy`
and `cdk destroy`.

1. Clean up the earlier attempts, whichever exist (IAM > Users, IAM > Roles):
   - the user `pa-deployer`: it has AdministratorAccess and no way to sign in, so it is an
     unused admin identity;
   - a user literally named `PA_DEV_USER` (that was a placeholder, never a name to create);
   - the role `pa-deploy`, and the inline policy `pa-dev-assume-deploy` on your `pa-dev` user.
2. Give the new profile its region (this writes to `~/.aws/config`):

   ```bash
   aws configure set region us-east-2 --profile pa-deploy
   ```

3. Sign in:

   ```bash
   aws login --profile pa-deploy
   ```

   A browser tab opens on the AWS sign-in page. Sign in the way you open the console; if you're
   already in the console, the page may offer that session, so pick it. No browser? Add
   `--remote` and follow the printed link.

   If the browser ends on "127.0.0.1 refused to connect", the CLI was no longer waiting for
   the sign-in to come back to it (the command had exited, or the tab came from an earlier
   try). Run the command again and keep the terminal open until it finishes, or use
   `aws login --profile pa-deploy --remote`, which shows a code to paste back into the terminal
   instead of using that local address.

4. Check who you are:

   ```bash
   aws sts get-caller-identity --profile pa-deploy
   ```

   The `Arn` should contain `assumed-role/AccountFullAccessRole/`. If `aws login` is refused
   instead (the SCP may block it as well), keep the error and note how you reach the console
   (for example through an access-portal page): that decides the next short-lived option. Don't
   fall back to long-lived admin access keys.

5. Bootstrap CDK once. This creates the `CDKToolkit` stack: an S3 bucket, an ECR repository, IAM
   roles and an SSM parameter, with storage costing cents a month. The SCP may block some of it;
   the error names the denied action.

   ```bash
   cdk bootstrap aws://ACCOUNT_ID/us-east-2 --profile pa-deploy
   ```

   If CDK says it can't load credentials for the profile (an older CDK that doesn't read
   `aws login` sessions), add a helper profile to `~/.aws/config` that asks the AWS CLI for them,
   and give CDK `--profile pa-deploy-cdk` instead:

   ```ini
   [profile pa-deploy-cdk]
   credential_process = aws configure export-credentials --profile pa-deploy --format process
   region = us-east-2
   ```

6. When you've finished deploying, sign out:

   ```bash
   aws logout --profile pa-deploy
   ```

**What this doesn't cover.** While you're signed in (up to 12 hours), any program running as you
on this laptop could use the `pa-deploy` profile, Claude Code included. The deny rules and
the project's no-surprise-cloud-changes rule forbid deploys without your OK, but the habit that closes the gap is
signing out after each deploy. Whatever protects your normal console sign-in (the organization's
MFA, if it has one) protects this sign-in too.

### 1b. Read-only access for `pa-dev` (so Claude Code can run `make diff`)

IAM > Users > `PA_DEV_USER` > Add permissions > **Create inline policy** > JSON, name it
`pa-dev-cdk-read`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ReadStacks",
      "Effect": "Allow",
      "Action": ["cloudformation:Describe*", "cloudformation:Get*", "cloudformation:List*"],
      "Resource": "*"
    },
    {
      "Sid": "ReadBootstrapVersion",
      "Effect": "Allow",
      "Action": "ssm:GetParameter",
      "Resource": "arn:aws:ssm:us-east-2:ACCOUNT_ID:parameter/cdk-bootstrap/*"
    },
    {
      "Sid": "CdkLookups",
      "Effect": "Allow",
      "Action": "sts:AssumeRole",
      "Resource": "arn:aws:iam::ACCOUNT_ID:role/cdk-hnb659fds-lookup-role-ACCOUNT_ID-us-east-2"
    },
    {
      "Sid": "ReadQuotas",
      "Effect": "Allow",
      "Action": ["servicequotas:ListServiceQuotas", "servicequotas:GetServiceQuota"],
      "Resource": "*"
    }
  ]
}
```

Every action is read-only (the lookup role is CDK's own read-only role). `make diff` will run
`cdk diff` without creating change sets, so no write permission is needed. If a diff reports a
missing permission, its error names it; add only that.

---

## 2. Budget-alert email address

Nothing to create yet. Pick the address that should get the alerts. Phase 5's stack reads it from
CDK context and refuses to synthesize without it, so a budget never exists without a recipient.
Give it at deploy time, either:

```bash
cdk deploy --all -c budgetEmail=you@example.com --profile pa-deploy
```

or once, outside the repository, in `~/.cdk.json` (CDK merges this user-level context):

```json
{"context": {"budgetEmail": "you@example.com"}}
```

Never put it in the repository's `cdk.json` or `cdk.context.json`. AWS Budgets emails the address
directly (no subscription to confirm); the budget's *Alerts* tab shows each threshold.

---

## 3. Check whether your credits cover Claude on Bedrock

**First, who holds the bill.** This account is a member of someone else's AWS Organization
(section 1a). In a member account, credits and the bill usually sit with the organization's
management account, so the pages below may be empty or denied for you. If they are, ask that
organization's administrator two things: do the credits cover Claude on Bedrock (sold through AWS
Marketplace), and is there a spending limit or budget on this account already?

Otherwise, signed in to the console (the `pa-dev` user can't read billing):

1. **Billing and Cost Management > Credits.** For each credit, open it and note the remaining
   amount, the expiry date and **Applicable products**. Check that Amazon Bedrock is included and
   whether third-party or AWS Marketplace charges are excluded.
2. **Billing and Cost Management > Bills >** current month > *Charges by service*. Find the
   Claude charges: they appear either under **Amazon Bedrock** or under **AWS Marketplace** (as a
   Claude model "Amazon Bedrock Edition" line). Then look at the bill's **Credits** section: is a
   credit applied against those lines?
3. **Cost Explorer >** this month > *Group by: Service* > filter *Charge type* = Usage, then
   *Charge type* = Credit. If the Claude usage line has a matching negative credit line, the
   credits cover it.

Charges can take up to a day to appear. If credits do **not** cover Claude, the plan's fallback
is Nova Pro for the Phase 7 grid (the agent itself can stay on Haiku 4.5: about 2 to 3 cents a
case). Tell Claude Code the result so it can tick the box in `docs/PROGRESS.md`.

---

## 4. Ask for a higher Bedrock quota (before Phase 7)

Live evals now run one case at a time at about 10 to 12 model calls a minute; faster runs were
throttled. Phase 7's grid is about 500 runs (about 3,000 model calls).

Bedrock quotas are per region, and the project calls Bedrock from **us-east-2** since 2026-11-22.
The us-east-2 values, read 2026-11-22 with `pa-deploy`:

| Quota (per minute) | Current | Adjustable |
|---|---|---|
| Global cross-region requests, Claude Haiku 4.5 | 10 | yes |
| Global cross-region tokens, Claude Haiku 4.5 | 5,000,000 | yes |
| Global cross-region requests, Claude Sonnet 4.6 | 10 | yes |
| Global cross-region tokens, Claude Sonnet 4.6 | 6,000,000 | yes |
| Cross-region requests, Amazon Nova Pro (the judge) | 25 | no |

So the limit that bites is **10 requests per minute**, the same rate the us-east-1 runs hit. The
token quotas are already far above what the evals use (about 10,000 tokens per call).

**Why the self-service request fails.** AWS's *default* for these two request quotas is 10,000 per
minute; this account has a lower value (10) applied, as AWS often does for new accounts. Service
Quotas only accepts requests above the default, so asking for 60 there fails with "You must
provide a quota value greater than the default quota value of 10000.0" (seen 2026-11-22). Lifting
an account back toward the default goes through AWS Support instead:

1. Console, region **us-east-2** > search **Support** > **Support Center** > **Create case**.
2. Choose **Looking for service quota increases?** > **Create case** (or pick *Service limit
   increase*). Service: **Amazon Bedrock**; Region: **US East (Ohio)**.
3. Request 1: quota *Global cross-region model inference requests per minute for Anthropic
   Claude Haiku 4.5*, new value **60**. *Add another request*: the same quota for Claude Sonnet
   4.6, new value **30**. No token-quota or Nova Pro request is needed.
4. Use case description (plain text works):

   > This account's applied quota for global cross-region inference requests per minute is 10 for
   > Claude Haiku 4.5 and Claude Sonnet 4.6, below the AWS default of 10,000, so Service Quotas
   > rejects a request for 60. We run sequential evaluations of a prior-authorization review agent
   > on synthetic data: about 500 runs of about 6 model calls each, about 10,000 tokens per call.
   > 10 requests per minute throttles these runs. Please raise the us-east-2 values to 60 (Haiku
   > 4.5) and 30 (Sonnet 4.6).

5. Contact method **Web** > **Submit**. The Support CLI (`aws support create-case`) needs a
   Business support plan, so use the console.
6. If creating the case is refused with "explicit deny in a service control policy", the
   organization's administrator has to raise the quota for you.

Check the applied values afterwards (works with `pa-dev`):

```bash
aws service-quotas get-service-quota --service-code bedrock --quota-code L-E5084BBA --region us-east-2 --profile pa-dev --query Quota.Value
```

(`L-E5084BBA` is Haiku 4.5 and `L-F6E116D7` is Sonnet 4.6 in this account.)

Approval can take from minutes to a few days, and new accounts are sometimes granted less than
asked. Once granted, raise `RPM` for `make eval-live` (Makefile) accordingly.

---

## 5. Deploy the Phase 5 stacks (owner only)

Claude Code never deploys (its local permission settings deny `cdk deploy`). These are the exact
commands, in order. **No Docker is needed.** Before each synth, CDK builds one zip bundle
(`infra/bundle.py`): Linux arm64 libraries pinned in `uv.lock`, downloaded by uv, plus the
`pa_agent` source. The agent (AgentCore direct code deployment) and both tool Lambdas run from
it, and it reaches AWS as an S3 upload (about 134 MB unzipped). The first synth needs network to
download the wheels.

**What gets created:** 71 resources in seven stacks (`PaData`, `PaKnowledge`, `PaGuardrail`,
`PaState`, `PaTools`, `PaAgent`, `PaObservability`), all tagged `project=pa-review-agent`.
`make diff` lists them. The budget e-mail comes from `~/.cdk.json`, as in section 2.

1. Sign in and check who you are (the `Arn` should contain `assumed-role/AccountFullAccessRole/`):

   ```bash
   aws login --profile pa-deploy
   ```

   ```bash
   aws sts get-caller-identity --profile pa-deploy
   ```

2. Deploy everything, with the AgentCore Policy engine in **log-only** mode (`infra/cdk.json`
   says `"policyMode": "LOG_ONLY"`). CDK shows the IAM changes and asks before it applies them.
   The stacks that are already deployed report "no changes"; the rest take about 10 minutes.

   ```bash
   cd infra && cdk deploy --all --profile pa-deploy
   ```

   If CDK can't load the `aws login` credentials, use the `pa-deploy-cdk` helper profile from
   section 1a step 5.

3. Ingest the policy text into the Knowledge Base (one ingestion job, under $0.01):

   ```bash
   uv run python scripts/kb_sync.py --profile pa-deploy
   ```

   It prints the job's statistics (2 documents) and three passages for a test query.

4. Run the smoke test in log-only mode (three live cases on Claude Haiku 4.5, about $0.08):

   ```bash
   uv run python scripts/smoke_test.py --profile pa-deploy
   ```

   Expect `5/5 checks passed`, including "Gateway let it through (log-only); the code guard
   refused it (POLICY_BLOCKED)". Paste the output (it contains no secrets) back to Claude Code.

5. Switch the Policy engine to **enforce**: change `"policyMode"` in `infra/cdk.json` to
   `"ENFORCE"` (or ask Claude Code to make and commit that change), then redeploy only the agent
   stack and run the smoke test again:

   ```bash
   cd infra && cdk deploy PaAgent --profile pa-deploy
   ```

   ```bash
   uv run python scripts/smoke_test.py --profile pa-deploy
   ```

   Expect `5/5`, now with "refused at the Gateway; the Lambda never ran (no audit event)".

6. Confirm the alert e-mails: open the **AWS Notification - Subscription Confirmation** e-mail
   from SNS and click *Confirm subscription* (alarm e-mails); then open **Billing and Cost
   Management > Budgets > pa-review-agent-monthly > Alerts** and check the four thresholds
   (25%, 50%, 100% actual, 100% forecasted) and your address. Budgets e-mails you directly; there
   is nothing to confirm for it.

7. Sign out:

   ```bash
   aws logout --profile pa-deploy
   ```

**Optional: AgentCore traces.** Tracing is off (`"agentTracing": false` in `infra/cdk.json`):
sending the runtime's traces to X-Ray needs CloudWatch **Transaction Search**, an account-wide
setting, and the first deploy failed without it. Metrics, logs, the dashboard and the alarms
don't need it. To turn traces on later (an account setting change, so it's your call; the
organization may not allow it): CloudWatch console > Settings > *Transaction Search* > Enable,
then set `"agentTracing": true` in `infra/cdk.json` and run
`cd infra && cdk deploy PaAgent --profile pa-deploy`.

**Tear down:** section 8. `make destroy` asks once for all stacks, then deletes buckets and
tables too: all data is synthetic and rebuilt from git. A few things outlive the stacks; section
8 lists them.

**If a deploy fails**, keep the first `CREATE_FAILED` event (CloudFormation console > stack >
Events) and give it to Claude Code. The likeliest places, because the docs don't settle them,
are the Cedar validation (`FAIL_ON_ANY_FINDINGS`) and X-Ray delivery under the organization's
policies.

## 6. Deploy the Phase 6 stacks: API, console and live URL (owner only)

Adds two stacks (`PaApi`, `PaUi`), one table (`pa_counters` in `PaState`) and new code for the
agent and the tool Lambdas. `make diff` on 2026-11-23 showed 6 stacks changing, **no resource
replaced or deleted**. Still no Docker: the console runs AWS's stock Python image and downloads
its own zip (about 107 MB) from the CDK asset bucket at start.

**Monthly cost while it runs** (approximate, us-east-2 list prices; check the Pricing
Calculator): the console's Fargate task (0.5 vCPU, 1 GB, arm64, always on) about $13; its
Application Load Balancer about $16 plus public IPv4 addresses about $7-11; the secret $0.40;
the HTTP API, Lambdas and DynamoDB cents at demo volume. About **$35-45 a month**, almost all
of it the console; `cd infra && cdk destroy PaUi --profile pa-deploy` stops that part and
leaves the API working. Agent runs cost about $0.02 each and the daily cap (200) bounds them.

1. Sign in (as in section 5, step 1):

   ```bash
   aws login --profile pa-deploy
   ```

2. **Check that us-east-2 has a default VPC** (ECS Express Mode puts the console's load
   balancer in it; `pa-dev` can't read EC2, so Claude Code couldn't check):

   ```bash
   aws ec2 describe-vpcs --region us-east-2 --filters Name=isDefault,Values=true --query "Vpcs[].VpcId" --profile pa-deploy
   ```

   A `vpc-...` id: go on. An empty list `[]`: tell Claude Code; the options are creating the
   default VPC (`aws ec2 create-default-vpc`, a cloud change, your call) or passing two public
   subnet ids with `-c uiSubnetIds=subnet-a,subnet-b` on the deploy below.

3. Upload both zip bundles in retried chunks (your network dropped CDK's single-stream upload
   before):

   ```bash
   make publish-bundle
   ```

   Expect two lines, `PaTools: uploaded ...` and `PaUi: uploaded ...` (or "already in S3").

4. Deploy. CDK shows the IAM changes (new roles for the API, runner, console task and the
   Express Mode infrastructure role) and asks before applying them. About 10 to 15 minutes; the
   console service is the slowest part.

   ```bash
   cd infra && cdk deploy --all --profile pa-deploy
   ```

5. Run the Phase 6 acceptance checks (four live agent runs, about $0.10):

   ```bash
   make verify-live
   ```

   Expect `7/7 checks passed`: the secret is required; flow 1 approve; flow 2 pend, resubmit,
   approve; flow 3 route, refused unguarded denials, clinician deny; the stage throttle answers
   429s; the daily cap answers 429 and creates nothing; the console's health check. Paste the
   output (it holds no secrets) back to Claude Code.

6. Read the console password (generated by Secrets Manager at deploy; it never appears in
   git or in chat). Run it in your own terminal and don't paste the value anywhere:

   ```bash
   aws secretsmanager get-secret-value --secret-id pa-review-agent/api-secret --query SecretString --output text --profile pa-deploy
   ```

   The console URL is the `PaUi.ConsoleUrl` output of the deploy (`https://...ecs.us-east-2.on.aws`).
   Sign in, put a reviewer id in the sidebar, and try the three demo flows.

7. **Before sharing the URL with anyone**, confirm the console asks for the password (open it
   in a private window) and share the password separately from the link. Rotating it later:
   `aws secretsmanager put-secret-value --secret-id pa-review-agent/api-secret --secret-string <new> --profile pa-deploy`;
   the API picks it up within five minutes.

8. Optional cleanup between demos (asks first; deletes cases, never the audit trail):

   ```bash
   make demo-reset
   ```

9. Sign out:

   ```bash
   aws logout --profile pa-deploy
   ```

**If the console doesn't come up**, the task's logs are in the `PaUi.ConsoleLogGroup` output's
log group: the `fetch/...` stream shows the S3 copy, the `console/...` stream Streamlit's start.

## 7. Nightly live eval in GitHub Actions (Phase 7, owner only)

Adds one stack, `PaCi`: a GitHub OIDC identity provider and one role,
`NightlyEvalRole`, that only this repository's `main` branch can assume (for at most an hour).
The role may call one Bedrock model (Claude Haiku 4.5 through its global profile) and read
the eval-artifacts bucket. Nothing else: no tables, no Gateway, no writes. No access key is
created or stored. `make diff` on 2026-11-28 showed `PaCi` as new (provider, role, policy,
output) and nothing replaced or deleted anywhere.

**Cost:** IAM is free; each nightly run is about $0.19 (10 cases on Haiku 4.5, capped at $1),
so about **$6 a month** while the schedule is on. Turn it off any time: GitHub → Actions →
eval-live → "Disable workflow".

1. Sign in:

   ```bash
   aws login --profile pa-deploy
   ```

2. **Check whether the account already has a GitHub OIDC provider.** An account can hold only
   one per issuer, and an organization may have created it:

   ```bash
   aws iam list-open-id-connect-providers --profile pa-deploy
   ```

   No entry ending in `token.actions.githubusercontent.com`: go on. One exists: add
   `-c githubOidcProviderArn=<that ARN>` to the deploy below, so `PaCi` reuses it.

3. Deploy only the new stack (it reads one export from `PaData`, which is already deployed):

   ```bash
   cd infra && cdk deploy PaCi --profile pa-deploy
   ```

   CDK lists the IAM changes and asks. Copy the `PaCi.NightlyEvalRoleArn` output.

4. Give the workflow the role ARN as a **repository variable** (an ARN identifies the role and
   is not a secret; the trust policy is what protects it):

   ```bash
   gh variable set PA_EVAL_ROLE_ARN --repo omvyas77/pa-review-agent --body "$(aws cloudformation describe-stacks --stack-name PaCi --region us-east-2 --profile pa-deploy --query "Stacks[0].Outputs[?OutputKey=='NightlyEvalRoleArn'].OutputValue" --output text)"
   ```

   It reads the ARN from the stack, so nothing is typed by hand. (The first attempt set the
   variable to this runbook's placeholder text, and the workflow failed with "Source Account ID
   is needed if the Role Name is provided".) The role trusts GitHub's *immutable* OIDC subject
   for this repository, `repo:omvyas77@130580363/pa-review-agent@1465839864:ref:refs/heads/main`
   (owner and repository with their numeric ids; `gh api
   repos/omvyas77/pa-review-agent/actions/oidc/customization/sub` shows the prefix). With the
   name-only subject, STS refused the token: "Not authorized to perform
   sts:AssumeRoleWithWebIdentity".

5. **The workflow must be on `main`.** GitHub runs scheduled workflows, and offers the "Run
   workflow" button, only for workflow files on the default branch. As of 2026-11-28, PR #4
   (`agent-core` into `main`) is open, and `origin/agent-core` stops at the region move
   (e2e9d1d): Phases 5 to 7 are 26 local commits not yet pushed. Pushing them updates PR #4,
   CI runs on it, and merging it puts `eval-live.yml` on `main`. Both are your call: Claude
   Code asks before pushing anything.

6. Run it once by hand, then watch it:

   ```bash
   gh workflow run eval-live.yml --repo omvyas77/pa-review-agent --ref main
   ```

   ```bash
   gh run watch --repo omvyas77/pa-review-agent
   ```

   Expect "Live smoke eval with the gates" to print the headline and five `PASS` gates, and an
   artifact `eval-live-<run id>` with `results.jsonl`. That run is the Phase 7 acceptance item
   "the nightly workflow has passed at least once".

7. Sign out:

   ```bash
   aws logout --profile pa-deploy
   ```

Deploying `PaCi` does not touch the other stacks. The next full deploy (`cdk deploy --all`)
also ships this phase's code to the agent and the Lambdas: the repair fix for split tool
calls, the `quote_is_chart_text` citation check, and the red-team charts in the warehouse.
Run `make publish-bundle` first, as in section 6.

## 8. Tear down (owner only, when the project is done)

Claude Code can't run any of this (its local permission settings deny `cdk destroy` and
`make destroy`). Everything here deletes or reads; nothing creates. All data is synthetic and
rebuilt from git, so nothing needs a backup. To stop only the monthly cost and keep the API,
delete just the console: `cd infra && cdk destroy PaUi --profile pa-deploy`.

**Before you start**

1. Sign in (as in section 5, step 1):

   ```bash
   aws login --profile pa-deploy
   ```

2. Turn off the nightly eval, which would fail every night once its role is gone:

   ```bash
   gh workflow disable eval-live.yml --repo omvyas77/pa-review-agent
   ```

   ```bash
   gh variable delete PA_EVAL_ROLE_ARN --repo omvyas77/pa-review-agent
   ```

3. Write down the console's log group name; the stack keeps that log group on purpose (section 6,
   "If the console doesn't come up"), and its name is only in the stack outputs:

   ```bash
   aws cloudformation describe-stacks --stack-name PaUi --query "Stacks[0].Outputs[?OutputKey=='ConsoleLogGroup'].OutputValue" --output text --region us-east-2 --profile pa-deploy
   ```

**Delete the stacks**

4. Run:

   ```bash
   make destroy
   ```

   This is `cd infra && cdk destroy --all --profile pa-deploy`. CDK synthesizes the app first
   (it rebuilds the zip bundles, so it needs network for a few minutes), then asks **once**,
   "Are you sure you want to delete: ..." with every stack on one line (checked in the CDK CLI
   2.1145 source; it does not ask per stack). Answer `y`. It deletes dependents first (from
   the synthesized manifest): `PaUi`, `PaObservability` and `PaCi`, then `PaApi`, then
   `PaAgent`, then `PaTools`, `PaKnowledge` and `PaGuardrail`, and `PaData` and `PaState` last.
   The console's Express Mode service and the AgentCore runtime take the longest. `PaCi` may
   report that it doesn't exist if you never deployed it; that's fine.

   If a stack ends in `DELETE_FAILED`, keep its first failed event (CloudFormation console >
   stack > Events), run `make destroy` again, and give the event to Claude Code if it fails
   twice.

**Check what is left.** Each command only reads. An empty answer (`[]` or nothing) means done.

5. No project stacks remain:

   ```bash
   aws cloudformation list-stacks --region us-east-2 --profile pa-deploy --query "StackSummaries[?starts_with(StackName,'Pa') && StackStatus!='DELETE_COMPLETE'].[StackName,StackStatus]" --output text
   ```

6. Log groups that stacks don't delete: the console's (kept on purpose), the AgentCore
   runtime's (AgentCore creates it; the stack only set its retention), and those of CDK's
   helper Lambdas (log retention, bucket auto-delete). They cost cents, and expire after a month
   where retention is set. To see them:

   ```bash
   aws logs describe-log-groups --region us-east-2 --profile pa-deploy --query "logGroups[?contains(logGroupName,'Pa') || contains(logGroupName,'bedrock-agentcore')].logGroupName" --output text
   ```

   Delete each one you no longer want (an irreversible delete of logs; your call):

   ```bash
   aws logs delete-log-group --log-group-name <name> --region us-east-2 --profile pa-deploy
   ```

7. The API secret. Depending on how CloudFormation deleted it, it is gone or "scheduled for
   deletion" for up to 30 days, and while scheduled its name can't be reused, so a redeploy
   inside that window fails on `PaApi`:

   ```bash
   aws secretsmanager list-secrets --include-planned-deletion --region us-east-2 --profile pa-deploy --query "SecretList[?starts_with(Name,'pa-review-agent')].[Name,DeletedDate]" --output text
   ```

   Nothing listed: done. Listed with a date: it deletes itself on schedule. Only if you redeploy
   before then, delete it now (irreversible):

   ```bash
   aws secretsmanager delete-secret --secret-id pa-review-agent/api-secret --force-delete-without-recovery --region us-east-2 --profile pa-deploy
   ```

8. Anything else still tagged with the project. The tagging API can list a deleted resource for a
   while after it's gone, so look again a day later before chasing an entry:

   ```bash
   aws resourcegroupstaggingapi get-resources --tag-filters Key=project,Values=pa-review-agent --region us-east-2 --profile pa-deploy --query "ResourceTagMappingList[].ResourceARN" --output text
   ```

9. The console's load balancer. Express Mode creates it and deletes it with the service; check
   that none is left in us-east-2 (an ALB left behind costs about $16 a month):

   ```bash
   aws elbv2 describe-load-balancers --region us-east-2 --profile pa-deploy --query "LoadBalancers[].[LoadBalancerName,CreatedTime]" --output text
   ```

10. Billing: in **Billing and Cost Management > Bills**, the next day's charges for ECS,
    Elastic Load Balancing, Bedrock AgentCore and Lambda should drop to zero. The budget
    `pa-review-agent-monthly` and its alarm topic were deleted with `PaObservability`, so no
    more alert e-mails come.

**Outside the stacks** (keep or remove; each is your call)

11. **CDK bootstrap** (`CDKToolkit`, from section 1a). `cdk destroy` leaves it. Its S3 asset
    bucket holds every zip bundle ever uploaded and its ECR repository holds the layers from the
    early Docker attempts; together they cost cents a month. Keep it if you may deploy again.
    To remove it for good: empty the bucket (all versions) and the ECR repository, then delete
    the `CDKToolkit` stack in the CloudFormation console; the bucket is retained by design, so
    delete it after the stack.
12. **IAM user behind `pa-dev`** and its inline policies `pa-dev-bedrock`, `pa-dev-cdk-read` and
    `pa-dev-guardrail`: deactivate or delete the access key in the IAM console (Users > the user
    > Security credentials) and delete the policies.
13. **GitHub OIDC provider:** deleted with `PaCi` if `PaCi` created it. If it already existed
    (section 7, step 2), it stays: the organization may use it.
14. **Your machine:** the `pa-dev`, `pa-deploy` and `pa-deploy-cdk` profiles in `~/.aws/config`,
    the budget e-mail in `~/.cdk.json`, and `~/.docker/daemon.json`'s extra keys from Phase 5.
    `data/raw/` (about 1 GB of Synthea output) and `infra/cdk.out/` can go; both are rebuilt.
15. Sign out:

    ```bash
    aws logout --profile pa-deploy
    ```

Service Quotas requests and Support cases need no cleanup.
