# Shared model budget

The private Lambda `solace-demo-ai-budget` in Frankfurt coordinates Scoop, SAM Cards, ABC Shop retail chat and the two Agent Mesh chat relays. Its AWS role reads the Frankfurt LiteLLM secret and updates a single DynamoDB item. Consumers can invoke the function using AWS IAM. The meter receives cost classes, tickets and costs. It never needs a user prompt.

## Deployment

Generate the CloudFormation template with `python3 stack.py`. The stack takes a `SecretArn` parameter for the shared primary. Use the existing stack and inspect the change set before applying an update. Preserve the DynamoDB ledger. The stack includes the sampling schedule, IAM role and log retention. The service has no function URL. The ECS and SAM Cards worker policies are in the respective applications. The retail service has its inline code and role in the Canadian `sam-retail-demo-chat` CloudFormation stack.

Use `python3 -m unittest -q test_meter` in this directory for isolated tests. For a live balance check invoke the function with a JSON object whose `op` is `status`. Balances are integer microdollars. The status check makes no inference request. For example, 15000 represents $0.015.

## Accounting

The UTC month limit is the smaller of $100 or €95 converted with the ECB USD reference rate. The function refreshes the rate every six hours and tolerates a cached rate for seven days. It refreshes the gateway expenditure at least every 45 seconds during active use. An EventBridge rule samples every 15 minutes while idle. Failed checks prevent new paid calls. A lower provider allowance takes precedence. Jobs with `automatic=true` stop at 65% of the shared monthly total or of the provider limit.

A caller requests a reservation using `op=reserve` and a supported `kind`. Only a successful ticket authorizes a model request. The caller reports the response cost with `op=finish`, `ticket` and `cost`. Duplicate receipts have no effect. If a cost is missing the full reservation counts. The meter compares the provider counter with reconciled local spending and counts the higher figure plus outstanding reservations. It carries usage across provider resets and key changes. A newly introduced key contributes the spend it already reports. Concurrent ledger updates retry after a DynamoDB conditional conflict.

A finite reservation is an estimate. Calls in flight, provider delays, unmetered consumers and changing FX can affect the final bill. Direct calls using a separate credential, cloud infrastructure and subscriptions fall outside this meter. A provider administrator must set any hard per-key limit.

## Agent Mesh

Build `mesh/Dockerfile` using only the two files in `mesh/` as context. The two deployments each use the name `demo-ai-meter`, a namespace-only service account with IAM web identity, an immutable regional ECR image digest, an internal ClusterIP on port 8080, and a Kubernetes secret of the same name with field `ROUTE_KEY`. Bind the trust policy to the exact cluster issuer, namespace and service account. Allow only invoking the meter and reading the shared primary. Use no ingress. The cluster route key authenticates local callers. Keep that key distinct from the LiteLLM provider key.

The relay accepts the two approved chat models. It limits completion tokens and forwards chat or streamed tool calls only to the pinned LiteLLM endpoint. Where streams omit a price, the relay estimates it from returned token counts and the prices in `relay.py`. The provider counter is a second check. Recheck these constants if the gateway changes pricing. All seven registered models use their cluster's internal service. The deployments refresh the provider key every two minutes. Preserve the relay and smoke-test the orchestrators before changing login, alias or broker settings.
