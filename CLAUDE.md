# AI Kubernetes Incident Responder

Diagnoses Kubernetes incidents and posts the cause and a suggested fix as a PagerDuty
note. It is read-only by design: it never changes the cluster, and a human applies fixes.

```text
pod crashes -> Prometheus -> Alertmanager -> PagerDuty incident
  -> signed v3 webhook -> cloudflared tunnel -> responder (FastAPI + SQLite queue)
  -> evidence: Kubernetes API, Prometheus, Loki (filled by Alloy)
  -> open model on Ollama -> PagerDuty note
```

Full install, troubleshooting and cleanup: `docs/SETUP.md`. Design and limits: `README.md`.

## Commands

```sh
pip install -r requirements-dev.txt
python -m pytest -q
helm lint helm/incident-responder
# k8s/manifest.yaml is this output; regenerate it after chart changes
helm template incident-responder helm/incident-responder
```

The user works in Windows PowerShell 5.1. Commands for them must paste as one block:
wrap multi-line steps in `. { ... }`, especially with `Read-Host`, which otherwise
swallows the next pasted line.

## Layout

| Path | Purpose |
|---|---|
| `app/main.py`, `app/queue.py` | Webhook, signature check, job queue and worker |
| `app/pipeline.py` | Collects evidence, fits it to the model's input, posts the note |
| `app/kubernetes_client.py`, `app/prometheus.py`, `app/loki.py` | Evidence sources |
| `app/vllm.py` | Prompt and model call |
| `helm/incident-responder/` | Chart for the responder and Ollama |
| `infrastructure/eks/` | eksctl config and the default `gp3` StorageClass |
| `infrastructure/monitoring/` | Values for kube-prometheus-stack, Loki and Alloy |
| `infrastructure/responder.values.yaml` | Chart values for the EKS deployment |
| `infrastructure/tunnel/` | Demo-only public HTTPS URL |
| `infrastructure/demo/` | Two fixable crashing apps |

## Deployment facts

- EKS cluster `incident-demo`, `ap-south-1`, Kubernetes 1.36. Nodes: two `t3.large`, plus
  one `m7i.xlarge` (`model-cpu`) for the model. It costs money while it exists.
- Helm releases: `monitoring`, `loki` and `alloy` in namespace `monitoring`;
  `incident-responder` in `incident-responder`. Service URLs depend on these names.
- The responder image is the only one built here; it is pushed to ECR. After changing
  `app/`, push a new tag and run `helm upgrade` with it.
- Secrets exist only in the cluster: `pagerduty-routing-key` (`monitoring`) and
  `incident-responder-secrets` (`incident-responder`). Never commit or print them.
- `infrastructure/eks/cluster.local.yaml` is Git-ignored and holds the user's IP allowlist.

## Decisions and lessons

- **No Bedrock or paid model API.** `VLLM_*` settings accept any OpenAI-compatible
  endpoint; the name does not mean vLLM is used.
- **Model is `qwen2.5:7b`.** `llama3.2` (3B) kept reporting `CrashLoopBackOff` as the cause.
  The plain chart still defaults to `llama3.2` so that it fits small nodes.
- **Prompt changes need both demo cases retested** (missing Service and OOM). A rule
  tuned to one broke the other. The key rule is repeated after the evidence
  (`REMINDER`) because small models follow what they read last.
- **Input is tight:** 4096 tokens of context, 6000 characters of evidence. Raise
  `ollama.contextLength` and `maxEvidenceChars` together. Repeated log lines are merged
  and Alertmanager's `Source:` links dropped to save space.
- **CPU inference takes about 2 minutes per incident**, one at a time. The model timeout is 1200 s.
- **Only alerts labelled `pagerduty: "true"` page.** Alerts must carry `namespace` and `pod`,
  and PagerDuty alert grouping must be off, or evidence collection is skipped.
- **Alloy runs as one replica** because it reads logs through the Kubernetes API; more
  replicas would duplicate them.
- **The responder runs as one replica** because its queue is SQLite on one volume.
- The Ollama volume is in `ap-south-1a`, so the `model-cpu` node must stay in that zone.

## Common problems

- **Incident without a note:** check the responder log. `POST / 404` means the webhook URL
  lacks `/webhooks/pagerduty`; `401` means the wrong signing secret; nothing at all
  usually means the tunnel restarted and its URL changed.
- The webhook fires only when an incident opens, so open incidents are not analyzed again.
- Notes appear under the name of the PagerDuty user whose email is configured.
- `kubectl` timing out usually means the user's public IP changed.

## Testing on the cluster

```sh
kubectl apply -f infrastructure/demo/crashloop.yaml -f infrastructure/demo/oom.yaml
```

This pages the on-call user. Incidents open in about 5-7 minutes and notes follow about 2
minutes later each. The header of each file gives the command that fixes it; the
incident then resolves in about 5-15 minutes. Clean up with `kubectl delete namespace demo`.

Status on 2026-12-25: both cases passed end to end, from crash to automatic resolution.
Not tested: the load balancer option in `docs/SETUP.md`, a GPU node, and a full reinstall
from the guide.
