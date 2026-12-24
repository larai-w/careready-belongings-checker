# cdk-nag findings (AWS Solutions rules) — baseline 2026-12-11

How to reproduce (no AWS account needed):

```bash
cd backend/infra
python3 -m pip install -r requirements.txt
CDK_NAG=1 npx aws-cdk@2 synth --quiet -o cdk.out.nag
# report: cdk.out.nag/AwsSolutions--CareReadyBackendStack-NagReport.csv
```

The check is opt-in (`CDK_NAG=1`), so the blocking synth step in CI is unchanged. CI runs it as a separate non-blocking step and prints the count. With findings present the synth exits non-zero; that is expected for a report-only step.

## Baseline: 15 non-compliant findings, 8 rules

| Rule | Count | Resource | First reading | Owner decision |
|---|---|---|---|---|
| APIG4 — route without authorization | 5 | `POST /v1/templates/redeem`, `/v1/ocr/items`, `/v1/feedback`, `/v1/push/subscribe`, `/v1/push/unsubscribe` | Likely intentional: the family-side app has no login. API throttling applies; the WAF web ACL exists in code but is **off by default** (cost decision 2026-08-17, enabled with `-c enable_waf=true` when the facility pilot starts), so today these routes rely on throttling only. Needs a written reason per route before suppressing | pending |
| APIG1 — no access logging on the HTTP API stage | 1 | `HttpApi/DefaultStage` | Candidate fix: enable access logs to CloudWatch Logs with a short retention and no request bodies (privacy runbook 17 applies) | pending |
| COG2 — user pool does not require MFA | 1 | `FacilityUserPool` | Facility staff accounts. Optional TOTP MFA is a candidate; forcing MFA affects onboarding | pending |
| COG8 — user pool not on the Plus feature plan | 1 | `FacilityUserPool` | Plus tier has per-user cost; probably accept with a reason | pending |
| IAM4 — AWS managed policy | 2 | `ApiFunction`, `PushSender` service roles | `AWSLambdaBasicExecutionRole` from CDK defaults; commonly accepted with a reason | pending |
| IAM5 — wildcard permissions | 2 | `ApiFunction`, `PushSender` default policies | Comes from CDK `grant*` helpers (e.g. DynamoDB index ARNs `/index/*`). Review each statement; suppress with evidence or narrow | pending |
| L1 — Lambda not on the latest runtime | 2 | `ApiFunction`, `PushSender` (python3.12) | python3.12 is GA and supported until 2028-10-31 (deprecation date). The rule's "latest" is python3.15, still a **preview** runtime (not for production per AWS); python3.13/3.14 are GA options but CI and deploy pin Python 3.12, so a move needs CI, bundling image and pywebpush wheels checked together. Suggest: accept with this reason now; plan the move in 2027 | pending |
| SNS3 — topic does not enforce SSL for publishers | 1 | `FeedbackTopic` | Candidate fix: `enforce_ssl=True` on the topic (small change) | pending |

Nothing here was found by running against the live account; it is a static check of the synthesized template. No resource was changed by this PR.

Related finding while preparing this: `backend/infra/requirements.lock.txt` cannot be installed as-is (pip reports a conflict between `aws-cdk-lib` and `aws-cdk.asset-awscli-v1==2.2.296`). CI uses `requirements.txt`, so CI is not affected.
