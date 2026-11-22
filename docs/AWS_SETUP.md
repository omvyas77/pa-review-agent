# AWS setup before Phase 5 (owner runbook)

Four one-time steps the owner runs before the AWS stacks are built. Nothing here is run by
Claude Code: it uses the `pa-dev` profile, which can call Bedrock and read, never deploy.
**Never paste keys, account ids or MFA codes into a chat.**

Placeholders: `ACCOUNT_ID` (12 digits: top-right menu in the console), `PA_DEV_USER` (the IAM
user behind the `pa-dev` profile: `aws sts get-caller-identity --profile pa-dev` shows it),
`MFA_ARN` (IAM > Users > `PA_DEV_USER` > Security credentials > assigned MFA device).

---

## 1. A deploy profile only you can use, and read access for `pa-dev`

### 1a. Deploy role, guarded by MFA (recommended for a one-person account)

Why a role behind MFA: `pa-dev`'s keys live on this laptop where Claude Code runs. The deploy
role can be assumed only with a fresh MFA code, which only you have, so a stray command can't
deploy even by accident (`.claude/settings.json` also denies `cdk deploy`).

1. Sign in to the console as an administrator, region **us-east-1**.
2. If `PA_DEV_USER` has no MFA device: IAM > Users > `PA_DEV_USER` > Security credentials >
   **Assign MFA device** > Authenticator app. Note the device ARN (`MFA_ARN`).
3. IAM > Roles > **Create role** > *AWS account* > *This account* > tick **Require MFA** >
   Next > attach **AdministratorAccess** > name it `pa-deploy` > Create. (CDK bootstrap and
   deploy create IAM roles, buckets, tables and more; narrow this after Phase 5 if you like.)
4. IAM > Users > `PA_DEV_USER` > Add permissions > **Create inline policy** > JSON, name it
   `pa-dev-assume-deploy`:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Action": "sts:AssumeRole",
         "Resource": "arn:aws:iam::ACCOUNT_ID:role/pa-deploy",
         "Condition": {"Bool": {"aws:MultiFactorAuthPresent": "true"}}
       }
     ]
   }
   ```

5. Add the profile to `~/.aws/config` (a file, not a chat):

   ```ini
   [profile pa-deploy]
   role_arn = arn:aws:iam::ACCOUNT_ID:role/pa-deploy
   source_profile = pa-dev
   mfa_serial = MFA_ARN
   region = us-east-1
   duration_seconds = 3600
   ```

6. Test it in your own terminal (it asks for an MFA code):

   ```bash
   aws sts get-caller-identity --profile pa-deploy
   ```

   The `Arn` should end in `assumed-role/pa-deploy/...`.

7. Bootstrap CDK once (creates the `CDKToolkit` stack: an S3 bucket, an ECR repository, IAM
   roles and an SSM parameter; storage costs cents a month):

   ```bash
   cdk bootstrap aws://ACCOUNT_ID/us-east-1 --profile pa-deploy
   ```

   If the CDK CLI does not prompt for the MFA code, export short-lived credentials first and
   drop `--profile`:

   ```bash
   eval "$(aws configure export-credentials --profile pa-deploy --format env)"
   cdk bootstrap aws://ACCOUNT_ID/us-east-1
   ```

*Alternative:* IAM Identity Center with an AdministratorAccess permission set and
`aws configure sso --profile pa-deploy`. Also short-lived credentials, but enabling it creates
an AWS Organization, which is more than a one-person account needs.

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
      "Resource": "arn:aws:ssm:us-east-1:ACCOUNT_ID:parameter/cdk-bootstrap/*"
    },
    {
      "Sid": "CdkLookups",
      "Effect": "Allow",
      "Action": "sts:AssumeRole",
      "Resource": "arn:aws:iam::ACCOUNT_ID:role/cdk-hnb659fds-lookup-role-ACCOUNT_ID-us-east-1"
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

As an administrator (the `pa-dev` user can't read billing):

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

1. Console, region **us-east-1** > **Service Quotas** > AWS services > **Amazon Bedrock**.
2. Search `Claude Haiku 4.5`. The agent calls a **global cross-region inference profile**, so
   pick the quotas whose names say *global cross-region* (or *cross-region*) model inference:
   one for **requests per minute**, one for **tokens per minute**. Note the current value.
3. Select each > **Request increase at account level**. Suggested values:
   - Claude Haiku 4.5: 60 requests per minute, 500,000 tokens per minute.
   - Claude Sonnet 4.6 (Phase 7 comparison): 30 requests per minute, 300,000 tokens per minute.
   - Amazon Nova Pro (the judge; `us.` cross-region profile): 60 requests per minute.
4. If a quota shows *Adjustable: No*, open **Support Center > Create case > Service limit
   increase > Amazon Bedrock** and ask for the same values. A plain justification works:
   "Sequential batch evaluation of about 500 short requests (about 10,000 tokens each) against
   Claude Haiku 4.5 through global cross-region inference; current limits throttle at about 10
   requests per minute."

CLI equivalent (with the deploy profile; quota codes differ per account, so list them first):

```bash
aws service-quotas list-service-quotas --service-code bedrock --region us-east-1 --profile pa-deploy --query "Quotas[?contains(QuotaName, 'Claude Haiku 4.5')].[QuotaName,QuotaCode,Value,Adjustable]" --output table
```

```bash
aws service-quotas request-service-quota-increase --service-code bedrock --quota-code QUOTA_CODE --desired-value 60 --region us-east-1 --profile pa-deploy
```

Approval can take from minutes to a few days, and new accounts are sometimes granted less than
asked. Once granted, raise `RPM` for `make eval-live` (Makefile) accordingly.
