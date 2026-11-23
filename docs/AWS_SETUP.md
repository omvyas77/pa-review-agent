# AWS setup before Phase 5 (owner runbook)

Four one-time steps the owner runs before the AWS stacks are built. Claude Code works with the
`pa-dev` profile, which can call Bedrock and read, never deploy.
**Never paste keys, passwords or account ids into a chat.**

Placeholders (replace them; never create anything with these names): `ACCOUNT_ID` (12 digits:
top-right menu in the console), `PA_DEV_USER` (your **existing** IAM user behind the `pa-dev`
profile, the one with the active access key; `aws sts get-caller-identity --profile pa-dev`
prints its name at the end of the `Arn`).

---

## 1. A deploy profile only you can use, and read access for `pa-dev`

### 1a. A deploy user you sign in as through the browser (`aws login`, no MFA needed)

Why: `pa-dev`'s access keys live on this laptop, where Claude Code runs, and they can't deploy.
Deploy credentials should exist only after *you* sign in. `aws login` (AWS CLI 2.32 or later;
this laptop has 2.38) opens the AWS sign-in page in your browser and saves short-lived
credentials for one profile: they rotate every 15 minutes and expire within 12 hours. The
deploy user has a console password and **no access keys**, so no long-lived admin credential is
ever written to disk. `.claude/settings.json` also denies `cdk deploy` and `cdk destroy`.

(The first version of this runbook used an MFA-guarded role. The console offered no MFA option,
so that design was dropped on 2026-11-22. A role without the MFA condition would let `pa-dev`'s
keys deploy, which is exactly what this setup avoids.)

1. Sign in to the console as an administrator (the identity you used to create `PA_DEV_USER`),
   region **us-east-1**.
2. If you created a `pa-deploy` role or a `pa-dev-assume-deploy` policy while following the
   earlier version, delete both: IAM > Roles > `pa-deploy` > Delete, and IAM > Users >
   `PA_DEV_USER` > Permissions > `pa-dev-assume-deploy` > Remove. If you created a user
   literally named `PA_DEV_USER`, delete it too (IAM > Users > tick it > Delete user).
3. IAM > Users > **Create user**:
   - User name `pa-deployer`.
   - If the page shows **Provide user access to the AWS Management Console**, tick it > *I want
     to create an IAM user* > *Custom password*. Many accounts no longer show this checkbox;
     then skip it and turn console access on in the last bullet.
   - Next > *Attach policies directly* > **AdministratorAccess** > Next > **Create user**.
     (CDK bootstrap and deploy create IAM roles, buckets, tables and more; narrow this after
     Phase 5 if you like. If you do, also attach `SignInLocalDevelopmentAccess`, which
     `aws login` needs; AdministratorAccess already includes it.)
   - Do **not** create access keys for this user.
   - Console access, if you couldn't tick it above: IAM > Users > `pa-deployer` > **Security
     credentials** tab > *Console sign-in* > **Enable console access** > Enable > *Custom
     password* > Apply. Keep the password in your password manager.

     If your console shows no *Console sign-in* section, set the password from **CloudShell**
     instead (the `>_` icon in the console's top bar; it runs as you, the administrator):

     ```bash
     read -s -p "Password for pa-deployer: " PW; echo; aws iam create-login-profile --user-name pa-deployer --password "$PW" --no-password-reset-required; unset PW
     ```

     `read -s` keeps the password off the screen and out of the shell history. A
     `LoginProfile` block in the output means it worked; any error names what blocked it.
4. In your terminal, give the new profile its region (this writes to `~/.aws/config`):

   ```bash
   aws configure set region us-east-1 --profile pa-deploy
   ```

5. Sign in:

   ```bash
   aws login --profile pa-deploy
   ```

   A browser tab opens. Sign in as the **IAM user** `pa-deployer` (account ID, user name,
   password), not as root and not as `PA_DEV_USER`. If the page offers a session you're already
   signed in to, choose to sign in with a different identity. No browser? Add `--remote` and
   follow the printed link.

6. Check who you are:

   ```bash
   aws sts get-caller-identity --profile pa-deploy
   ```

   The `Arn` must end in `user/pa-deployer`. If it ends in `:root` or names another user, run
   `aws logout --profile pa-deploy` and sign in again.

7. Bootstrap CDK once. This creates the `CDKToolkit` stack: an S3 bucket, an ECR repository, IAM
   roles and an SSM parameter, with storage costing cents a month.

   ```bash
   cdk bootstrap aws://ACCOUNT_ID/us-east-1 --profile pa-deploy
   ```

   If CDK says it can't load credentials for the profile (an older CDK that doesn't read
   `aws login` sessions), add a helper profile to `~/.aws/config` that asks the AWS CLI for them,
   and give CDK `--profile pa-deploy-cdk` instead:

   ```ini
   [profile pa-deploy-cdk]
   credential_process = aws configure export-credentials --profile pa-deploy --format process
   region = us-east-1
   ```

8. When you've finished deploying, sign out:

   ```bash
   aws logout --profile pa-deploy
   ```

**What this doesn't cover.** While you're signed in (up to 12 hours), any program running as you
on this laptop could use the `pa-deploy` profile, Claude Code included. The deny rules and
CLAUDE.md invariant 7 forbid deploys without your OK, but the habit that closes the gap is
signing out after each deploy. MFA would add a second factor to the sign-in itself. If the
option appears later (IAM > Users > `pa-deployer` > Security credentials > Assign MFA device),
turn it on; nothing else here changes.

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
