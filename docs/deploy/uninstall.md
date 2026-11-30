# Uninstall

`helm uninstall` removes the release's workloads but leaves data and tenant resources in place on
purpose. Follow these steps to remove everything.

!!! danger "This deletes data"

    The steps below delete the agents namespace, the database volumes and the Valkey volume. Back
    up anything you want to keep first.

## 1. Delete projects

While the gateway is still running, delete the projects you created, in the dashboard or with the
CLI:

```bash
voiceplane projects list
voiceplane projects delete <project-id>
```

The gateway deletes each project's VoiceAgents, Secrets and ConfigMaps, stored recordings and the
namespace it created for the project. Namespaces it did not create are kept. See
[Security, auth & multi-tenancy](../security-and-auth.md) for the full sequence.

## 2. Delete the agents in the agents namespace

Agent pods are owned by their `VoiceAgent`, so deleting the VoiceAgents removes the pods too:

```bash
kubectl delete voiceagents --all -n voiceplane-agents
```

## 3. Uninstall the release

```bash
helm uninstall voiceplane -n voiceplane-system
```

## 4. Remove what Helm keeps

Helm leaves these behind:

| Resource | Why it stays | Remove it with |
|---|---|---|
| The agents namespace (`platform.agentsNamespace`) with its `voiceplane-tenant-quota`, `voiceplane-tenant-limits` and `voiceplane-agents-isolation` | `helm.sh/resource-policy: keep`, so agents left behind stay isolated | `kubectl delete namespace voiceplane-agents` |
| The gateway's SQLite volume (`<release>-gateway-data`) | `helm.sh/resource-policy: keep` | `kubectl delete pvc <release>-gateway-data -n voiceplane-system` |
| The Valkey volume | `valkey.persistence.keepOnUninstall: true` | `kubectl get pvc -n voiceplane-system`, then `kubectl delete pvc <name> -n voiceplane-system` |
| The bundled PostgreSQL volume | StatefulSet volumes outlive the StatefulSet | Same as above |
| The `VoiceAgent` CRD | Helm never deletes CRDs it installed from `crds/` | `kubectl delete crd voiceagents.voiceplane.io` |

Deleting the CRD deletes every remaining VoiceAgent in the cluster. Finally, delete the release
namespace:

```bash
kubectl delete namespace voiceplane-system
```

Volumes provisioned dynamically are usually deleted with their claims. Check your StorageClass's
`reclaimPolicy` if you need to keep or remove the underlying disks.
