# Saudi Labor Law RAG Agent

Bilingual (AR/EN) serverless RAG agent over the Saudi Labor Law, with article citations. Not legal advice.

## API

Live tracer: API Gateway REST (stream transfer mode) → Lambda (container, Lambda Web Adapter `response_stream`) → FastAPI.

```
curl -N -X POST "$(terraform -chdir=infra/live output -raw api_url)/chat" \
  -H 'content-type: application/json' -d '{"message":"What is the notice period?"}'
```

`GET /health` returns `{"status":"ok"}`. Event contract: [docs/stream-protocol.md](docs/stream-protocol.md). Run locally: `cd backend && uv run uvicorn labor_law_agent.api:app --reload`.

The deploy workflow applies the ECR repo, pushes `backend:<sha>`, applies the rest, then rolls the image out with `update-function-code` (Terraform ignores `image_uri` after creation). No reserved concurrency yet (deferred from #3): this account's Lambda concurrency limit is 10, and Lambda only allows reserving up to unreserved concurrency minus 100, so nothing can be reserved. Until then the caps are the stage throttle (2 req/s, burst 5) and the account limit of 10. After a Service Quotas increase (Lambda → "Concurrent executions") above 100, add `reserved_concurrent_executions = 5` to `aws_lambda_function.chat`.

## Infrastructure

```
PR ──► CI: backend (ruff, mypy, pytest) + terraform plan ──OIDC──► saudi-labor-law-rag-agent-github-plan (read-only)
main ──► Deploy: terraform apply ─────────────────────────OIDC──► saudi-labor-law-rag-agent-github-deploy
                                    state: s3://<bucket>/live/terraform.tfstate (+ .tflock, native S3 locking)
```

- `infra/bootstrap/` — split by concern (`state_bucket.tf`, `github_oidc.tf`, `iam_github_*_role.tf`); one-time, applied by a human with local state: state bucket, GitHub OIDC provider, plan/deploy roles.
- `infra/live/` — everything else; planned on PRs, applied on merge to `main`.

No AWS access keys are stored in GitHub. CI authenticates via GitHub OIDC; the deploy role trusts only `refs/heads/main`, the plan role only `pull_request` events from this repo.

### Bootstrap (once)

Requires Terraform >= 1.11 (native S3 locking) and admin AWS credentials on your machine.

```bash
cd infra/bootstrap
terraform init
terraform apply -var="state_bucket_name=<globally-unique-name>"
terraform output
```

If the account already has a GitHub OIDC provider (AWS allows one per URL), import it before `apply`, and run `terraform state rm aws_iam_openid_connect_provider.github_actions` before any `destroy` so other projects keep it:

```bash
terraform import -var="state_bucket_name=<name>" aws_iam_openid_connect_provider.github_actions arn:aws:iam::<account-id>:oidc-provider/token.actions.githubusercontent.com
```

Keep the resulting `terraform.tfstate` safe (it is git-ignored). The trust policies match GitHub's OIDC `sub` exactly. This repo uses the immutable format (`repo:OWNER@ID/REPO@ID:...`); if `AssumeRoleWithWebIdentity` is denied, compare `github_oidc_sub_prefix` with `gh api repos/<owner>/<repo>/actions/oidc/customization/sub --jq .sub_claim_prefix`.

Region is fixed to `us-east-1` in code (`variables.tf`, live backend block, workflow `env`). Then set these GitHub **repository variables** (Settings → Secrets and variables → Actions → Variables — not secrets, none are credentials):

| Variable | Value |
| --- | --- |
| `TF_STATE_BUCKET` | `state_bucket_name` output |
| `AWS_PLAN_ROLE_ARN` | `github_plan_role_arn` output |
| `AWS_DEPLOY_ROLE_ARN` | `github_deploy_role_arn` output |
| `AWS_INGEST_ROLE_ARN` | `github_ingest_role_arn` output |
| `PINECONE_INDEX_NAME` | e.g. `saudi-labor-law` (created on first ingest) |
| `BUDGET_ALERT_EMAIL` | address for AWS Budgets alerts (`budget_alert_email`) |

### Switching the chat model (no deploy)

The chat Lambda reads the active model id from SSM parameter `/saudi-labor-law-rag-agent/chat-model-id` (cached ~60 s per instance). Any Bedrock model id or cross-Region inference profile id works (IAM allows all); an SSM error or empty value keeps the current model and logs a warning. The model must support Converse tool use and be enabled in the Bedrock console; otherwise chat fails until you switch back.

```bash
aws ssm put-parameter --profile my-aws --region us-east-1 --overwrite --name /saudi-labor-law-rag-agent/chat-model-id --value zai.glm-4.7
```

Terraform seeds the parameter from `chat_model_id` and ignores later value changes. Spend is capped by the usage guard's daily token budget, with a hard backstop behind it (see Cost backstop).

### Cost backstop

An account-wide AWS Budgets cost budget (`monthly_cost_budget_usd`, default $5/month) emails `BUDGET_ALERT_EMAIL` at 50/80/100% of actual spend. At 100% a Budgets action automatically attaches `saudi-labor-law-rag-agent-deny-bedrock` to the chat Lambda role, so every chat call fails until you detach it (Budgets console → the budget → Actions → reverse, or `aws iam detach-role-policy`). It does not revert on its own when the month rolls over. Budget data lags actual spend by hours, so this is a backstop, not a precise cap.

## Law ingest

Source: the Arabic consolidated Labor Law on the Bureau of Experts (BOE) site,
<https://laws.boe.gov.sa/BoeLaws/Laws/LawDetails/08381293-6388-48e2-8ad2-a9a700f2aa94/1>.
The text is fetched at run time; it is not committed (tests use a short excerpt fixture).

```
BOE HTML ─► parse_articles ─► chunk_article (≤1500 chars) ─► Bedrock cohere.embed-multilingual-v3 ─► Pinecone upsert
              │ aborts on gaps/duplicates            ids art-<NNN>-<NN>, stale ids deleted
```

1. After `live` applies, set the key once: `aws secretsmanager put-secret-value --secret-id saudi-labor-law-rag-agent/pinecone-api-key --secret-string '<key>'`.
2. Run **Actions → Ingest** with the version date of the latest amendment in force. The serverless index (1024-d, cosine, `us-east-1`) is created on first run. Re-runs are idempotent.

Known gaps (v1):
- Articles 229–242 (penalties part) are skipped: the BOE page mixes pre-2013 numbering with renumbered and added articles (duplicate 233–235, "229 bis", unheaded "currently X / formerly Y" items).
- The BOE page only shows the first chapter heading, so `chapter` is mostly empty; `part` is set on every article.

Local plan against remote state:

```bash
cd infra/live
terraform init -backend-config="bucket=<bucket>"
terraform plan
```

Known trade-offs (revisit once the live stack has real resources):
- The deploy role has `AdministratorAccess`; scope it down. Protect `main` (required reviews + required `CI` checks), since any workflow on `main` can assume it.
- Any same-repo PR can assume the read-only plan role. Fork PRs get no OIDC token, so their plan job fails.

### Evals

`backend/evals/labor_law_questions.json` holds 18 questions (9 Arabic, 9 English; 3 each of lookup, multi-article, calculator, follow-up, out-of-scope and law-is-silent) with reference answers and expected articles. The answers were drafted from the current Arabic BOE text on 2026-12-27. The owner reviewed them against an English translation; the Arabic questions and answers have not had a separate human review.

The manual `Eval` workflow (Actions → Eval → Run workflow) asks a model every question once and scores each answer:

- **Judge** (Claude Opus 4.6, one call per answer): correctness, groundedness, retrieval relevance. The scoring rules are `JUDGE_PROMPT` in `backend/src/labor_law_agent/evals/judge.py`.
- **Exact checks**: expected articles cited, calculator inputs, SAR amount.

It needs the repository secret `LANGSMITH_API_KEY` (a LangSmith service key) and `infra/bootstrap` applied. A run takes about 5 to 10 minutes, because it stays under this account's Bedrock limits (10 requests a minute for Haiku 4.5, 5 for Opus 4.6). It costs roughly $1 and counts toward the monthly AWS budget, which stops the live chat at 100%. It is not a deploy gate: with 3 questions per type, small score changes are noise, so read the failures.

Each run uploads an artifact with:

- `report.md`: scores overall, by language and by type, plus cost and model time. Shows the change against `backend/evals/baseline.json` if that file exists.
- `summary.json`: commit it as `backend/evals/baseline.json` to make a run the baseline.
- `hand_check.csv`: 15 answers without the judge's verdicts. Fill in `your_verdict` (`correct` or `wrong`) before opening the report, then measure how often the judge agrees:

```bash
cd backend
uv run python -m labor_law_agent.evals agreement --hand-check hand_check.csv --answers answers.json
```

#### Results

Claude Haiku 4.5 (the live model), 18 questions, **one run** on 2026-12-29, saved as `backend/evals/baseline.json`. Answers change from run to run, so a difference of one or two questions can be chance.

| Check | All | Arabic | English |
| --- | --- | --- | --- |
| Correct (judge) | 17/18 | 9/9 | 8/9 |
| Supported by the law text (judge) | 13/14 | 6/7 | 7/7 |
| Search found the needed articles (judge) | 12/14 | 6/6 | 6/8 |
| Expected articles cited | 10/12 | 5/6 | 5/6 |
| Calculator inputs correct | 2/4 | 1/2 | 1/2 |
| SAR amount stated | 3/4 | 2/2 | 1/2 |

The model took 3.2 s per answer on average (model time only). The run cost $0.19 for the answers and $0.43 for the judge.

Known failures:

- Asked for an end-of-service award, the agent once asked the user to confirm the Hijri calendar instead of applying it by default and giving the amount.
- In one follow-up it gave the right award but worked it out itself instead of using the calculator.
- On remote work it correctly said the law gives no such right, then added a claim the retrieved articles do not support.

**Is the judge right?** The owner marked 14 answers from an earlier run (2026-12-28) before seeing the judge's verdicts: 6 in English and 8 Arabic ones through an English translation made by an AI assistant. For one of the 14, the owner asked the assistant's opinion first. The judge agreed on 11. The other 3 were follow-up questions that the judge failed by mistake, because it was not told that the first message had already been answered. After that fix it agreed on those 3 as well, but the fix was made with them in view, so this is not independent proof.

#### Test a prompt change before merging

The `Eval` workflow only runs from `main` (the AWS role trusts no other branch), and a merge to `main` deploys. To measure a change to the prompt, tools, search or model before it goes live, run the same suite from your branch with your own AWS login:

```bash
cd backend
read -s "LANGSMITH_API_KEY?LangSmith service key: " && export LANGSMITH_API_KEY  # zsh
AWS_PROFILE=my-aws AWS_REGION=us-east-1 \
PINECONE_INDEX_NAME=saudi-labor-law \
PINECONE_API_KEY_SECRET_ID=saudi-labor-law-rag-agent/pinecone-api-key \
  uv run python -m labor_law_agent.evals run --model haiku --output-dir /tmp/nizam-eval
```

It costs the same as a workflow run. Read `/tmp/nizam-eval/report.md`: it shows the change against the baseline and lists every failed answer. Merge if the change helped, and commit the new `summary.json` as `backend/evals/baseline.json` in the same pull request.

### Public chat UI

`frontend/` is a Vite + React page using AI SDK UI's custom-backend SSE protocol.
Requires Node 22.12+ (CI uses Node 24). For local development:

```sh
# Terminal 1, from backend/ — no AWS calls, stub answers and quotas disabled
uv run uvicorn labor_law_agent.api:app --port 8000
# Terminal 2, from frontend/
npm ci
npm run dev
```

Open `http://127.0.0.1:5173`. `VITE_API_URL` defaults to the local stub; set it
in `frontend/.env.local` to a different API origin including its stage path.
Production builds get this public URL from `terraform output -raw api_url` in CI;
never put credentials in `VITE_*` variables. A non-local API must allow the UI's
origin through `FRONTEND_ORIGIN` (production is set from the CloudFront domain).

The page supports Arabic/English layout, streaming, expandable article excerpts,
calculator/search status, daily quota and typed limit messages. New conversation
resets the client thread. Cross-turn conversation memory remains open in #7: each request
currently contains only the latest message. For the calculator, send the complete last
monthly wage in SAR, start date, end date and termination reason together in one message,
including previously shared values. Use Gregorian ISO dates (YYYY-MM-DD); also state if
your contract or work regulations specify Gregorian service periods instead of the
default Hijri calendar.
The UI keeps a question allowance across new conversations; the stub reports zero
because quotas are off, while production reports the real remaining allowance.

On merge to main, both frontend and backend checks must pass before deployment.
Terraform adds a private S3 bucket and CloudFront distribution with OAC; CI uploads
hashed assets, publishes `index.html` last, then invalidates the entrypoint. Previous
hashed assets are retained for open clients. `terraform -chdir=infra/live output -raw
frontend_url` gives the live URL after deployment. Existing OIDC deploy/plan roles
already cover these resources; no new credentials or Lambda are introduced.

Frontend and Terraform verification is manual in v1. After deploy, smoke-test the
live page at mobile width: streamed answer, Arabic direction, expandable citations,
calculator status, quota and new conversation. Check both 429 reasons (daily IP
quota and global budget), CORS preflight/thread header, and that direct S3 object
access is denied. Architecture and verified dependency docs: `docs/chat-ui-plan.md`.
