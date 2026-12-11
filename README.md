# MCP Gateway en libre-service

Déclarer un serveur MCP derrière la gateway MCP d'Agent Router avec une ressource
courte, centrée sur l'utilisateur, sans écrire le YAML de la gateway.

```yaml
apiVersion: mcp.platform.example.com/v1alpha1
kind: MCPServer
metadata:
  name: jira-mcp
spec:
  host: jira-mcp.example.com
  tools:
    include: [get_ticket, update_ticket]
```

Les CRD et les CR ne sont **jamais appliquées sur le cluster**. Une pipeline GitLab
valide la CR, la transforme en ressources Agent Router et applique ces dernières.

## Contenu

| Chemin | Rôle |
|---|---|
| `crds/` | Les deux CRD, utilisées comme schéma de validation et comme documentation |
| `transformer/mcpgen.py` | Validation et transformation CR → ressources Agent Router |
| `transformer/platform.yaml` | Réglages de la plateforme (gateway, namespace, domaines autorisés, authentification des clients) |
| `ci/mcp-selfservice.gitlab-ci.yml` | Template de pipeline inclus par les dépôts des équipes |
| `ci/rbac.yaml` | Droits Kubernetes de la pipeline |
| `examples/consumer-repo/` | Dépôt type d'une équipe : ses CR et son `.gitlab-ci.yml` |

## Les deux ressources

**`MCPServer`** : « j'ai un serveur MCP ». Hôte, filtre de tools, authentification vers le serveur.
Publié sur `<pathPrefix>/<name>`, par exemple `/mcp/jira-mcp`.

**`MCPToolset`** (facultatif) : « mon agent a besoin de ces tools ». Agrège plusieurs `MCPServer`
derrière un seul endpoint et peut réduire les tools de chacun, jamais les élargir.

| CR | Ressources générées |
|---|---|
| `MCPServer` | `Backend` + `BackendTLSPolicy` (si https) + `MCPRoute` (si `expose: true`) |
| `MCPToolset` | une `MCPRoute` avec un `backendRef` par serveur |

Correspondance des champs de `MCPServer` :

| Champ | Devient |
|---|---|
| `host`, `port` | `Backend.spec.endpoints[].fqdn` |
| `scheme: https`, `tls.caConfigMap` | `BackendTLSPolicy` (AC système ou AC privée) |
| `path` | `MCPRoute.spec.backendRefs[].path` |
| `tools.*` | `backendRefs[].toolSelector` |
| `auth.apiKey` | `backendRefs[].securityPolicy.apiKey.secretRef` |
| `auth.forwardHeaders` | `backendRefs[].forwardHeaders` |

À savoir côté utilisateur :

- la gateway préfixe les tools par le nom du serveur : `jira-mcp__get_ticket` ;
- les exclusions l'emportent sur les inclusions ; sans filtre, tous les tools sont exposés ;
- le Secret de `auth.apiKey` doit exister dans le namespace de la gateway, avec la clé `apiKey` ;
  il n'est pas géré par ce dépôt ;
- si un en-tête transmis par le client vise le même en-tête que le jeton de service, celui du client prime.

## Pipeline

```
merge request   : mcp:validate → mcp:plan     (dry-run serveur + diff contre le cluster)
branche défaut  : mcp:validate → mcp:deploy   (apply + suppression de ce qui a disparu de Git)
```

- `mcp:validate` : schéma des CRD, champs inconnus refusés, noms uniques, domaines autorisés,
  https obligatoire, cohérence des toolsets ; produit `rendered/` en artefact.
- `mcp:plan` : `kubectl apply --dry-run=server` puis `kubectl diff` ; le diff est l'objet de la revue.
- `mcp:deploy` : `kubectl apply --prune`, limité aux ressources étiquetées avec le dépôt source.
  Supprimer une CR dans Git supprime ses ressources.

Chaque dépôt ne voit que ses ressources (label `mcp.platform.example.com/source`), et la pipeline
refuse d'écraser une ressource de même nom publiée par un autre dépôt.

## Essai en local

```sh
python3 -m venv .venv && .venv/bin/pip install -r transformer/requirements.txt
.venv/bin/python transformer/mcpgen.py render --crs examples/consumer-repo/mcp --out rendered
```

## Mise en place

1. Adapter `transformer/platform.yaml` (gateway, namespace, versions d'API, domaines, OAuth).
2. Appliquer `ci/rbac.yaml` et donner à l'agent GitLab l'accès CI aux dépôts des équipes.
3. Autoriser les dépôts des équipes à lire ce dépôt avec leur job token.
4. Dans chaque dépôt d'équipe : le `.gitlab-ci.yml` de `examples/consumer-repo/`, un répertoire `mcp/`,
   branche par défaut protégée et approbation de merge request obligatoire.
