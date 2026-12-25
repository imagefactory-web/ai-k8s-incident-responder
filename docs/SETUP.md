# Setup from scratch on AWS EKS

This guide goes from an empty AWS account to a crashing pod whose AI analysis
appears as a note on a PagerDuty incident. Commands are for Windows PowerShell;
run them from the repository root, in one window, because later steps reuse
variables from earlier ones.

Copy each block whole, including the `. {` and `}` lines where present, paste it, and
press Enter. The braces make PowerShell read the whole block before running it.

```text
crashing pod -> Prometheus -> Alertmanager -> PagerDuty incident
                                                   | signed webhook
                                                   v
PagerDuty note <- open model (Ollama) <- responder collects pod status, metrics, logs
```

| Application | Purpose | Where it runs |
|---|---|---|
| Prometheus, Alertmanager, Grafana | Metrics, alerts, dashboards | EKS, `monitoring` |
| Loki, Alloy | Log storage and collection | EKS, `monitoring` |
| Ollama with `qwen2.5:7b` | Open model that writes the analysis | EKS, `incident-responder` |
| Incident responder | This project | EKS, `incident-responder` |
| cloudflared | Temporary public HTTPS URL for the webhook | EKS, `incident-responder` |
| PagerDuty | Incidents and notes | SaaS account |

No Bedrock, OpenAI or other paid model API is used, and no model API key is needed.

> **Cost:** the cluster bills from step 2 until you finish step 8, even when idle:
> the EKS control plane, two `t3.large` nodes, one `m7i.xlarge` node for the model
> (about $5 a day by itself), their public IPv4 addresses, and EBS
> volumes. Expect several US dollars a day; check current `ap-south-1` prices and
> set an AWS budget alert first. This is a demo, not a production design.

## 1. Tools and accounts

You need an AWS identity allowed to create EKS, EC2, VPC, IAM, CloudFormation and
ECR resources, a PagerDuty account, and Docker Desktop running.

The cluster uses Kubernetes 1.37, so `kubectl` must be 1.35 or newer and `eksctl`
must be a recent release. Open PowerShell with **Run as administrator**, or Chocolatey
fails with "Access is denied":

```powershell
choco upgrade -y eksctl kubernetes-cli
```

If AWS CLI v2, Helm or Docker Desktop is missing, install it too. Skip any you already
have, so that you do not end up with two copies.

Then, in a normal window:

```powershell
kubectl version --client
eksctl version
aws configure                 # skip if you already have a working profile
aws sts get-caller-identity   # confirm this is the account you want to bill
docker info
```

## 2. Create the cluster

```powershell
.\infrastructure\eks\prepare-local-config.ps1
Get-Content .\infrastructure\eks\cluster.local.yaml
```

The script copies the example config and allows only your current public IP to
reach the Kubernetes API. If it says the file already exists, check that the file has
`version: "1.37"` and your current IP. Billing starts with the next command, which
usually takes 15-20 minutes:

```powershell
eksctl create cluster -f .\infrastructure\eks\cluster.local.yaml
kubectl get nodes             # three nodes, Ready
kubectl apply -f .\infrastructure\eks\storageclass.yaml
```

If `kubectl` later starts timing out, your public IP has probably changed; see
[Troubleshooting](#troubleshooting).

## 3. Build and push the image

```powershell
. {
  $Region   = "ap-south-1"
  $Tag      = "0.2.0"
  $Account  = aws sts get-caller-identity --query Account --output text
  if (-not $Account) { throw "AWS login failed; run: aws configure" }
  $Registry = "$Account.dkr.ecr.$Region.amazonaws.com"

  $Repo = aws ecr describe-repositories --region $Region --query "repositories[?repositoryName=='incident-responder'].repositoryName" --output text
  if (-not $Repo) { aws ecr create-repository --repository-name incident-responder --region $Region }

  aws ecr get-login-password --region $Region | docker login --username AWS --password-stdin $Registry
  if ($LASTEXITCODE) { throw "ECR login failed" }
  docker build --platform linux/amd64 -t "$Registry/incident-responder:$Tag" .
  if ($LASTEXITCODE) { throw "Docker build failed" }
  docker push "$Registry/incident-responder:$Tag"
  if ($LASTEXITCODE) { throw "Docker push failed" }
  Write-Host "DONE: $Registry/incident-responder:$Tag"
}
```

## 4. PagerDuty: service and keys

PagerDuty needs four values from you. Menu names vary slightly between account
types: newer accounts have **Settings** where others have **Integrations**.

| Value | Used by | Direction |
|---|---|---|
| Integration key | Alertmanager | Opens incidents |
| REST API key | Responder | Reads alerts, writes notes |
| User email | Responder | Author of the notes |
| Webhook signing secret (step 6) | Responder | Verifies incoming webhooks |

1. **Service.** Go to **Services > Service Directory > New Service**. Name it
   `eks-incident-demo` and pick an escalation policy that includes you. If asked
   about alert grouping, **turn it off**: the responder skips evidence collection
   when one incident mixes alerts from different pods.
2. **Integration key.** On the service's **Integrations** tab, add
   **Events API V2** and copy its **Integration Key**.
3. **REST API key.** Go to **Integrations > Developer Tools > API Access Keys** (or
   **Settings > API Access Keys**) and create a key. Leave **Read-only** unchecked,
   because the responder writes notes. It is shown only once.
4. **User email.** Use the login email of a real user in this PagerDuty account.

## 5. Install monitoring

```powershell
. {
  kubectl create namespace monitoring

  $RoutingKey = Read-Host "PagerDuty Integration Key"
  kubectl create secret generic pagerduty-routing-key -n monitoring --from-literal=routing-key=$RoutingKey

  helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
  helm repo add grafana https://grafana.github.io/helm-charts
  helm repo add grafana-community https://grafana-community.github.io/helm-charts
  helm repo update prometheus-community grafana grafana-community

  helm upgrade --install monitoring prometheus-community/kube-prometheus-stack --version 96.9.5 `
    -n monitoring -f .\infrastructure\monitoring\kube-prometheus-stack.values.yaml
  helm upgrade --install loki grafana-community/loki --version 22.6.1 `
    -n monitoring -f .\infrastructure\monitoring\loki.values.yaml
  helm upgrade --install alloy grafana/alloy --version 1.17.0 `
    -n monitoring -f .\infrastructure\monitoring\alloy.values.yaml

  kubectl get pods -n monitoring   # repeat until all are Running and ready
}
```

Keep the release names `monitoring` and `loki`; the service URLs depend on them.
Only alerts labelled `pagerduty: "true"` reach PagerDuty, so the chart's built-in
alerts will not page you.

To open Grafana at <http://localhost:3000> (user `admin`), run the
`port-forward` in a second window:

```powershell
$p = kubectl get secret monitoring-grafana -n monitoring -o jsonpath="{.data.admin-password}"
[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($p))
kubectl port-forward -n monitoring svc/monitoring-grafana 3000:80
```

## 6. PagerDuty: webhook

PagerDuty must reach the responder over public HTTPS. For a demo without a domain,
start a temporary Cloudflare tunnel (no account needed):

```powershell
kubectl create namespace incident-responder
kubectl apply -n incident-responder -f .\infrastructure\tunnel\cloudflared.yaml
kubectl rollout status deployment/cloudflared -n incident-responder
kubectl logs deployment/cloudflared -n incident-responder | Select-String "trycloudflare.com"
```

Copy the `https://....trycloudflare.com` URL. If you have a domain, use
[an AWS load balancer](#using-your-own-domain) instead.

In PagerDuty, go to **Integrations > Generic Webhooks (v3)** (or **Settings >
Generic Webhooks (v3)**) and create a webhook:

- **URL:** `https://YOUR-TUNNEL.trycloudflare.com/webhooks/pagerduty`
- **Scope:** Service, `eks-incident-demo`
- **Events:** only `incident.triggered`

Click **Add Webhook** and copy the signing secret from the confirmation window.

## 7. Install the responder and the model

```powershell
. {
  $PdToken  = Read-Host "PagerDuty REST API key"
  $PdEmail  = Read-Host "PagerDuty user email"
  $PdSecret = Read-Host "Webhook signing secret"
  kubectl create secret generic incident-responder-secrets -n incident-responder `
    --from-literal=pagerduty-token=$PdToken `
    --from-literal=pagerduty-from-email=$PdEmail `
    --from-literal=pagerduty-webhook-secret=$PdSecret

  helm upgrade --install incident-responder .\helm\incident-responder -n incident-responder `
    -f .\infrastructure\responder.values.yaml `
    --set image.repository="$Registry/incident-responder" --set image.tag=$Tag

  # The first start downloads the 4.7 GB model.
  kubectl rollout status deployment/incident-responder-ollama -n incident-responder --timeout=15m
  kubectl rollout status deployment/incident-responder-incident-responder -n incident-responder
}
```

Check that the public URL reaches the responder; it should return `ok`:

```powershell
Invoke-RestMethod https://YOUR-TUNNEL.trycloudflare.com/healthz
```

### Trigger a test incident

```powershell
kubectl apply -f .\infrastructure\demo\crashloop.yaml
kubectl logs deployment/incident-responder-incident-responder -n incident-responder -f
```

The incident should open in about 5-7 minutes, and the note follows about 2 minutes
later. When the log says `Incident job ... completed`, open the incident in PagerDuty
and look under **Notes**. The app crashes because the Service `orders-db` does not
exist, so the note should suggest creating it. Apply that fix:

```powershell
kubectl create service clusterip orders-db --tcp=5432 -n demo
```

The app recovers at its next restart, and the incident resolves by itself about 5-15
minutes later. For a second case, an app that runs out of memory, apply
`.\infrastructure\demo\oom.yaml`; its header shows the fix. Remove both with
`kubectl delete namespace demo`.

## 8. Clean up

Delete the volumes before the cluster, or their EBS disks can stay behind and keep
billing. This permanently removes everything created above:

```powershell
kubectl delete namespace demo --ignore-not-found
helm uninstall incident-responder -n incident-responder
helm uninstall alloy loki monitoring -n monitoring
kubectl delete pvc --all -n incident-responder
kubectl delete pvc --all -n monitoring
kubectl get pv                # wait until none are listed

eksctl delete cluster -f .\infrastructure\eks\cluster.local.yaml --wait
aws ecr delete-repository --repository-name incident-responder --region ap-south-1 --force
```

Check the EC2 console for leftover volumes or load balancers. In PagerDuty, delete
the webhook, the API key, and the service.

## Troubleshooting

| Symptom | Check |
|---|---|
| `kubectl` times out | Your IP changed. Run `aws eks update-cluster-config --name incident-demo --region ap-south-1 --resources-vpc-config publicAccessCidrs=NEW_IP/32` |
| Pods `Pending`, PVC unbound | `kubectl get storageclass` should show `gp3 (default)`; then `kubectl describe pvc` |
| No PagerDuty incident | Forward `svc/monitoring-kube-prometheus-prometheus` port 9090 and look at Alerts. If the alert is firing, read the logs of the `alertmanager` pod; a wrong integration key shows there |
| Alertmanager pod does not start | The `pagerduty-routing-key` secret is missing from `monitoring` |
| Incident opens, responder log is silent | The tunnel URL changed because the pod restarted. Read it from the logs again and edit the webhook URL |
| Webhook returns 401 | `pagerduty-webhook-secret` does not match this webhook. Recreate the secret and restart the responder |
| PagerDuty API returns 401 or 403 | Wrong or read-only REST API key |
| PagerDuty API returns 400 when adding the note | The email is not a user in this PagerDuty account |
| Note says "No unambiguous namespace/pod scope" | Alert grouping merged several pods into one incident; turn it off |
| Note says `loki collection failed` | `kubectl logs -n monitoring loki-0 -c loki` |
| Model request times out | CPU is busy or the model is too large; raise `vllmTimeoutSeconds` or use a smaller model |

Failed jobs retry up to five times. After changing a Kubernetes secret, run
`kubectl rollout restart deployment/incident-responder-incident-responder -n incident-responder`.

## Options

### Choosing a different model

`infrastructure/responder.values.yaml` uses `qwen2.5:7b` on the `model-cpu` node. In
tests on the same crash it named the missing database service and how to fix it, while
`llama3.2` (3B) only reported the crash loop. To save the cost of that node, remove
the `model-cpu` group from `cluster.local.yaml` before creating the cluster, and
delete everything from `vllmModel` down in the values file. The chart then falls
back to `llama3.2` on the `t3.large` nodes, with weaker analysis.

The `VLLM_*` settings accept any OpenAI-compatible endpoint, whether or not it is
vLLM. To use one hosted elsewhere, set `ollama.enabled=false` and `vllmBaseUrl`;
your logs and cluster details are then sent to that endpoint.

### Using your own domain

This replaces the tunnel with an AWS Application Load Balancer, which adds cost. You
need a domain and an **issued** ACM certificate for the hostname in `ap-south-1`.

```powershell
$Version = "v3.8.0"
Invoke-WebRequest "https://raw.githubusercontent.com/kubernetes-sigs/aws-load-balancer-controller/$Version/docs/install/iam_policy.json" -OutFile "$env:TEMP\lbc-policy.json"
$PolicyArn = aws iam create-policy --policy-name incident-demo-lbc --policy-document "file://$env:TEMP\lbc-policy.json" --query Policy.Arn --output text
eksctl create iamserviceaccount --cluster incident-demo --region ap-south-1 --namespace kube-system `
  --name aws-load-balancer-controller --attach-policy-arn $PolicyArn --approve

$VpcId = aws eks describe-cluster --name incident-demo --region ap-south-1 --query cluster.resourcesVpcConfig.vpcId --output text
helm repo add eks https://aws.github.io/eks-charts
helm upgrade --install aws-load-balancer-controller eks/aws-load-balancer-controller --version 3.8.0 `
  -n kube-system --set clusterName=incident-demo --set region=ap-south-1 --set vpcId=$VpcId `
  --set serviceAccount.create=false --set serviceAccount.name=aws-load-balancer-controller
```

Save this as `ingress.local.yaml` with your hostname, and add
`-f ingress.local.yaml` to the `helm upgrade` in step 7:

```yaml
ingress:
  enabled: true
  className: alb
  host: incidents.example.com
  annotations:
    alb.ingress.kubernetes.io/scheme: internet-facing
    alb.ingress.kubernetes.io/target-type: ip
    alb.ingress.kubernetes.io/listen-ports: '[{"HTTPS":443}]'
    alb.ingress.kubernetes.io/healthcheck-path: /healthz
```

The controller finds the ACM certificate by hostname. Point a DNS CNAME at the
address from `kubectl get ingress -n incident-responder`, set the PagerDuty webhook
URL to `https://incidents.example.com/webhooks/pagerduty`, and delete the
`cloudflared` deployment. When cleaning up, uninstall the responder first and wait
for the load balancer to disappear before deleting the cluster. Afterwards, delete
the policy with `aws iam delete-policy --policy-arn $PolicyArn`.
