# Cost tagging and config updates

What to change so this project's AWS cost is counted correctly, from an audit of the live account on 2026-11-30. Figures are November 2026 (data through the 29th). Background: [TAGGING_STRATEGY.md](../design/TAGGING_STRATEGY.md).

## What the audit found

- **Resource tags are complete except for a few free or AWS-created resources.** Every sports-predictor resource the tagging API returns carries all five tags. Section 3 lists the rest.
- **The project budget still undercounts.** It reads $36.39. The account total was $61.01, and most of the difference belongs to this project but can't be caught by its `Project` tag filter.

| Charge the project budget misses | November | Why | Fix |
|---|---|---|---|
| CloudWatch alarms | $11.40 | This project's alarms are tagged, but AWS bills them with no tag. Includes about $1 for doc-analysis | Cost category (section 2) |
| CloudWatch dashboards | $4.58 | Not tagged, and shared with doc-analysis's dashboard | Cost category |
| ECR storage | $2.39 | Registry is tagged `base-aws-environment` | Cost category |
| Bedrock model calls | $1.00 | No resource to tag; $0.21 carries `iamPrincipal/Project`, which the budget ignores | Cost category, user tag (section 4) |
| Cost Explorer requests | $0.76 | Can't be tagged | Cost category |
| AgentCore evaluations | $0.22 | Billed with no tag | Cost category |
| Route 53 zone | $0.51 | Untagged, shared domain | Leave as shared |

## 1. doc-analysis teardown

Do these in order.

- [ ] **Turn off or re-point Bedrock invocation logging first** (us-east-2). It is one setting for the account and region, and it sends this project's assistant prompts to doc-analysis's log group, role, KMS key and bucket. Off is fine: the assistant keeps its own 14-day turn log. To keep it, use a sports-predictor log group with 14-day retention.
- [ ] **Run the teardown from doc-analysis's own Terraform**, then check that the resources below are gone. They have no `Project` tag, so searching by tag won't find them.

| Untagged resource | Region |
|---|---|
| 10 alarms named `doc-analysis-*` | us-east-2 |
| Dashboard `doc-analysis-ai` | global |
| Secret `doc-analysis-secret` | us-east-2 |
| EventBridge rule `doc-analysis-svc-role-changed` | us-east-1 |
| Bucket `doc-analysis-tfstate-<account>` (delete last) | us-east-2 |

- [ ] **Decide about the documents bucket** (936 files, 604 MB) before it is deleted.
- [ ] **KMS keys (3):** schedule deletion only after the encrypted log group and invocation-log bucket are no longer needed. Deletion is permanent after the 7 to 30 day wait, and billing stops when it is scheduled.
- [ ] **Budget `doc-analysis-bedrock-monthly`** ($25) covers all Bedrock spend, so today it also watches this project's assistant. Replace it with a Bedrock or assistant budget here before deleting it.
- [ ] **Afterwards:** `doc-analysis-app` should stop growing in Cost Explorer, and KMS and the dashboard charge should drop to $0 (three dashboards are free).

## 2. Count untaggable charges with a cost category

Tags can't fix the table above. A cost category assigns charges by service as well as by tag, costs nothing, and can be used as a budget filter. Put it in the shared-infrastructure repository beside cost allocation tag activation, because it applies to the whole account.

- [ ] Create a cost category named `Project`, effective 2026-12-01. Starting it earlier would assign doc-analysis's share to this project. Rules run in order and the first match wins:

| Order | Value | Rule |
|---|---|---|
| 1 | `doc-analysis-app` | Tag `Project` = `doc-analysis-app` |
| 2 | `grpc-starter` | Tag `Project` = `AWS gRPC Starter - NodeJS/Flutter` |
| 3 | `net-watch` | Tag `Project` = `net-watch` |
| 4 | `sports-predictor` | Tag `Project` = `sports-predictor`, or tag `iamPrincipal/Project` = `sports-predictor` |
| 5 | `sports-predictor` | Service is CloudWatch, Amazon Bedrock, Claude Haiku 4.5 (Bedrock Edition), Bedrock AgentCore, Cost Explorer or ECR |
| Default | `shared` | Route 53, domain registration, AWS Config and anything else |

Rule 5 is right only while no other project uses those services. The two gRPC images in ECR are about 3% of the registry.

- [ ] In [budgets.tf](../Terraform/budgets.tf), change the project budget's filter to the cost category: `name = "CostCategory"`, `values = ["Project$sports-predictor"]` (build the string with `format`, as the file does now).
- [x] Monthly limit: the default is now $45. A `MONTHLY_LIMIT` GitHub variable overrides it, so check that none is still set to 30. Expected spend, counting everything above, is about $36 to $39 a month once the November 30 changes deploy.
- [ ] Update the assistant's cost snapshot (`Source/library/assistant/cost_snapshot.py`) to filter on the same cost category. It uses tags only, so its answers miss the same charges.

## 3. Tags to add

| Resource | Where to change it | Tag |
|---|---|---|
| ECR `professorchaos0802-container-registry` | Shared-infrastructure repo | Keep `base-aws-environment`; the cost category handles it |
| Hosted zone `professorchaos0802.com` | Shared-infrastructure repo | `Project = base-aws-environment` |
| **Done:** CloudFront log delivery, its source and destination | `cloudfront-standard-logging.tf` | The five standard tags |
| **Done:** this project's dashboards, AgentCore and Container Insights log groups, state bucket | `Terraform/scripts/tag_unmanaged_resources.py`, run after each apply | The five standard tags |
| `aws/spans`, `/aws/application-signals/data` | Account-level | None: shared. Set retention on the second, which has none |
| Secret `grpc-starter-flutter-secret` | gRPC project | `Project`, or delete: not read since 2026-01-07 |

"Done" rows take effect on the next deploy. Nothing in them adds to today's bill except the dashboards, and dashboard tags may not reach Cost Explorer: the alarms are tagged and still bill untagged. The cost category covers both.

These can't be tagged or cost nothing, so they are left alone: EventBridge schedules (their group is tagged), API Gateway methods and resources, Cognito app clients, CloudFront functions and policies, inline IAM policies, WAF associations, the VPC's default route table, security group and network ACL, and Lambda-managed network interfaces.

## 4. Tag the identity used for evals

- [ ] Add `Project = sports-predictor` to the IAM user that runs `run_eval.py`. Eval runs on the assistant's model were billed with no project: $0.61 of its $0.82 in November. Skip this if that user works on several projects, since all its Bedrock calls would count here.

## 5. Config and documentation to correct

- [x] **DynamoDB protection:** deletion protection is on for every table whatever the `Environment`, and the predictions table has point-in-time recovery (about 1.3 cents a month).
- [ ] `design/TAGGING_STRATEGY.md`:
  - `Environment` values are `development` / `production`, not `prod` / `dev`.
  - `Environment` is now an Active cost allocation tag.
  - `Sport` is missing `nhl`.
  - `aws_budgets_budget.per_sport` no longer exists; there is one project budget.
- [ ] `design/architecture.html` still says "2 AWS Budgets (total + per-sport)".
- [ ] `Sport = ncaa-fb` in old Cost Explorer data is now `ncaafb`. Six old task-definition revisions keep it; they cost nothing.

## 6. Check afterwards

- [ ] Cost Explorer, grouped by the `Project` cost category: only `sports-predictor`, small `grpc-starter` and `net-watch` amounts, and `shared` (about $0.55, plus $16 each October for the domain).
- [ ] The project budget's month-to-date figure matches the `sports-predictor` value.
- [ ] Allow 24 hours for new tags and for cost category results.
