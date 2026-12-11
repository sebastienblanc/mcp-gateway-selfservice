#!/usr/bin/env python3
"""mcpgen : transforme des CR MCPServer / MCPToolset en ressources Agent Router.

    mcpgen.py validate --crs mcp/
    mcpgen.py render   --crs mcp/ --out rendered/ --source <identifiant-du-depot>

Les CRD ne sont jamais installées sur le cluster : elles servent de schéma ici.
"""
import argparse
import ipaddress
import pathlib
import re
import shutil
import sys

import yaml
from jsonschema import Draft202012Validator

GROUP = "mcp.platform.example.com"
MANAGED_BY = "mcp-selfservice"
SOURCE_LABEL = f"{GROUP}/source"
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,48}[a-z0-9])?$")
HERE = pathlib.Path(__file__).resolve().parent
PLURALS = {"MCPRoute": "mcproutes", "Backend": "backends", "BackendTLSPolicy": "backendtlspolicies"}


class Errors(list):
    def add(self, where, msg):
        self.append(f"{where}: {msg}")


# --------------------------------------------------------------------------- schéma

def load_schemas(crd_dir):
    schemas = {}
    for f in sorted(pathlib.Path(crd_dir).glob("*.yaml")):
        crd = yaml.safe_load(f.read_text())
        version = next(v for v in crd["spec"]["versions"] if v["storage"])
        schemas[crd["spec"]["names"]["kind"]] = (version["name"], version["schema"]["openAPIV3Schema"])
    return schemas


def unknown_fields(obj, schema, path=""):
    """Un cluster élaguerait en silence les champs inconnus ; ici on les refuse (fautes de frappe)."""
    found = []
    if isinstance(obj, dict) and "properties" in schema:
        for key, value in obj.items():
            sub = schema["properties"].get(key)
            if sub is None:
                found.append(f"{path}{key}")
            else:
                found += unknown_fields(value, sub, f"{path}{key}.")
    elif isinstance(obj, list) and "items" in schema:
        for i, value in enumerate(obj):
            found += unknown_fields(value, schema["items"], f"{path[:-1]}[{i}].")
    return found


def apply_defaults(obj, schema):
    if isinstance(obj, dict):
        for key, sub in schema.get("properties", {}).items():
            if key not in obj and "default" in sub:
                obj[key] = sub["default"]
            if key in obj:
                apply_defaults(obj[key], sub)
    elif isinstance(obj, list) and "items" in schema:
        for value in obj:
            apply_defaults(value, schema["items"])


# --------------------------------------------------------------------------- chargement

def load_crs(cr_dir, schemas, errors):
    servers, toolsets = {}, {}
    files = sorted(p for p in pathlib.Path(cr_dir).rglob("*") if p.suffix in (".yaml", ".yml"))
    for f in files:
        try:
            docs = [d for d in yaml.safe_load_all(f.read_text()) if d is not None]
        except yaml.YAMLError as e:
            errors.add(f, f"YAML invalide : {e}")
            continue
        for doc in docs:
            kind = doc.get("kind") if isinstance(doc, dict) else None
            if kind not in schemas:
                errors.add(f, f"kind '{kind}' non géré (attendu : {', '.join(sorted(schemas))})")
                continue
            version, schema = schemas[kind]
            name = (doc.get("metadata") or {}).get("name")
            where = f"{f}: {kind}/{name}"
            before = len(errors)
            if doc.get("apiVersion") != f"{GROUP}/{version}":
                errors.add(where, f"apiVersion attendu : {GROUP}/{version}")
            if not isinstance(name, str) or not NAME_RE.match(name):
                errors.add(where, "metadata.name doit être un label DNS en minuscules (50 caractères max)")
            for e in sorted(Draft202012Validator(schema).iter_errors(doc), key=lambda e: list(e.path)):
                errors.add(where, f"{'.'.join(map(str, e.path)) or '<racine>'} : {e.message}")
            for field in unknown_fields(doc.get("spec"), schema["properties"]["spec"], "spec."):
                errors.add(where, f"champ inconnu : {field}")
            if len(errors) > before:
                continue
            if name in servers or name in toolsets:
                errors.add(where, "nom déjà utilisé par un autre MCPServer/MCPToolset (ils partagent les chemins)")
                continue
            apply_defaults(doc, schema)
            doc["_file"] = str(f)
            (servers if kind == "MCPServer" else toolsets)[name] = doc
    return servers, toolsets


# --------------------------------------------------------------------------- règles métier

def check_regexes(where, tools, errors):
    for key in ("includeRegex", "excludeRegex"):
        for pattern in (tools or {}).get(key, []):
            try:
                re.compile(pattern)
            except re.error as e:
                errors.add(where, f"tools.{key} '{pattern}' invalide : {e}")


def check_server(server, platform, errors):
    where = f"{server['_file']}: MCPServer/{server['metadata']['name']}"
    spec, hosts = server["spec"], platform.get("hosts", {})
    host = spec["host"]
    try:
        ipaddress.ip_address(host)
        errors.add(where, "spec.host doit être un nom DNS, pas une adresse IP")
    except ValueError:
        pass
    if any(host.endswith(s) for s in hosts.get("deniedSuffixes", [])):
        errors.add(where, f"spec.host '{host}' : domaine interdit par la plateforme")
    allowed = hosts.get("allowedSuffixes", [])
    if allowed and not any(host.endswith(s) for s in allowed):
        errors.add(where, f"spec.host '{host}' : domaine hors liste autorisée ({', '.join(allowed)})")
    if spec["scheme"] == "http" and not hosts.get("allowPlainHTTP", False):
        errors.add(where, "spec.scheme http refusé par la plateforme (https obligatoire)")
    if spec["scheme"] == "http" and spec.get("tls"):
        errors.add(where, "spec.tls n'a pas de sens avec scheme http")
    check_regexes(where, spec.get("tools"), errors)


def full_match(pattern, value):
    try:
        return re.fullmatch(pattern, value) is not None
    except re.error:  # déjà signalée par check_regexes sur le MCPServer
        return False


def merge_filter(where, server_tools, extra, errors):
    """Filtre effectif d'un serveur vu au travers d'un toolset : ne peut que réduire."""
    server_tools, extra = server_tools or {}, extra or {}
    merged = {}
    for key in ("exclude", "excludeRegex"):
        values = list(dict.fromkeys(server_tools.get(key, []) + extra.get(key, [])))
        if values:
            merged[key] = values
    server_restricts = bool(server_tools.get("include") or server_tools.get("includeRegex"))
    extra_restricts = bool(extra.get("include") or extra.get("includeRegex"))
    source = extra if extra_restricts else server_tools
    if server_restricts and extra_restricts:
        if extra.get("includeRegex"):
            errors.add(where, "tools.includeRegex impossible : le MCPServer restreint déjà ses tools, "
                              "listez-les avec tools.include")
        for tool in extra.get("include", []):
            in_list = tool in server_tools.get("include", [])
            in_regex = any(full_match(p, tool) for p in server_tools.get("includeRegex", []))
            if not (in_list or in_regex):
                errors.add(where, f"le tool '{tool}' n'est pas exposé par le MCPServer")
    for key in ("include", "includeRegex"):
        if source.get(key):
            merged[key] = list(source[key])
    return {k: merged[k] for k in ("include", "includeRegex", "exclude", "excludeRegex") if k in merged}


# --------------------------------------------------------------------------- rendu

def metadata(name, cr, platform, source):
    owner = cr["spec"].get("owner", {})
    annotations = {
        f"{GROUP}/origin": f"{cr['kind']}/{cr['metadata']['name']}",
        f"{GROUP}/file": cr["_file"],
    }
    for key in ("team", "contact"):
        if owner.get(key):
            annotations[f"{GROUP}/owner-{key}"] = owner[key]
    if cr["spec"].get("description"):
        annotations[f"{GROUP}/description"] = cr["spec"]["description"]
    return {
        "name": name,
        "namespace": platform["namespace"],
        "labels": {"app.kubernetes.io/managed-by": MANAGED_BY, SOURCE_LABEL: source},
        "annotations": annotations,
    }


def backend_resources(server, platform, source):
    name, spec = server["metadata"]["name"], server["spec"]
    port = spec.get("port") or (443 if spec["scheme"] == "https" else 80)
    out = [{
        "apiVersion": platform["apiVersions"]["backend"],
        "kind": "Backend",
        "metadata": metadata(name, server, platform, source),
        "spec": {"endpoints": [{"fqdn": {"hostname": spec["host"], "port": port}}]},
    }]
    if spec["scheme"] == "https":
        validation = {"hostname": spec["host"]}
        ca = spec.get("tls", {}).get("caConfigMap")
        if ca:
            validation["caCertificateRefs"] = [{"group": "", "kind": "ConfigMap", "name": ca}]
        else:
            validation["wellKnownCACertificates"] = "System"
        out.append({
            "apiVersion": platform["apiVersions"]["backendTLSPolicy"],
            "kind": "BackendTLSPolicy",
            "metadata": metadata(name, server, platform, source),
            "spec": {
                "targetRefs": [{"group": "gateway.envoyproxy.io", "kind": "Backend", "name": name}],
                "validation": validation,
            },
        })
    return out


def backend_ref(server, tools):
    name, spec = server["metadata"]["name"], server["spec"]
    ref = {"name": name, "kind": "Backend", "group": "gateway.envoyproxy.io", "path": spec["path"]}
    if tools:
        ref["toolSelector"] = tools
    auth = spec.get("auth", {})
    forwards = [{"name": h["from"], **({"backendHeader": h["to"]} if h.get("to") else {})}
                for h in auth.get("forwardHeaders", [])]
    if auth.get("apiKey"):
        api_key = {"secretRef": {"name": auth["apiKey"]["secretName"]}}
        header = auth["apiKey"].get("header")
        if header:
            api_key["header"] = header
        # Un en-tête transmis par le client sur la même cible prime sur le jeton de service.
        targets = {(h.get("to") or h["from"]).lower() for h in auth.get("forwardHeaders", [])}
        if (header or "Authorization").lower() in targets:
            api_key["injectionPolicy"] = "IfNotPresent"
        ref["securityPolicy"] = {"apiKey": api_key}
    if forwards:
        ref["forwardHeaders"] = forwards
    return ref


def mcp_route(cr, refs, platform, source):
    name, gateway = cr["metadata"]["name"], platform["gateway"]
    parent = {"group": "gateway.networking.k8s.io", "kind": "Gateway", "name": gateway["name"]}
    if gateway.get("namespace", platform["namespace"]) != platform["namespace"]:
        parent["namespace"] = gateway["namespace"]
    spec = {
        "parentRefs": [parent],
        "path": f"{platform['pathPrefix'].rstrip('/')}/{name}",
        "backendRefs": refs,
    }
    if platform.get("clientSecurityPolicy"):
        spec["securityPolicy"] = platform["clientSecurityPolicy"]
    return {
        "apiVersion": platform["apiVersions"]["mcpRoute"],
        "kind": "MCPRoute",
        "metadata": metadata(name, cr, platform, source),
        "spec": spec,
    }


def build(servers, toolsets, platform, source, errors):
    """Retourne {nom de fichier: [ressources]}."""
    out, used = {}, set()
    for name, server in servers.items():
        check_server(server, platform, errors)
        docs = backend_resources(server, platform, source)
        if server["spec"]["expose"]:
            docs.append(mcp_route(server, [backend_ref(server, server["spec"].get("tools"))], platform, source))
        out[f"mcpserver-{name}.yaml"] = docs
    for name, toolset in toolsets.items():
        where = f"{toolset['_file']}: MCPToolset/{name}"
        refs, seen = [], set()
        for entry in toolset["spec"]["servers"]:
            ref_where = f"{where}: servers[{entry['name']}]"
            if entry["name"] in seen:
                errors.add(ref_where, "serveur listé deux fois")
                continue
            seen.add(entry["name"])
            server = servers.get(entry["name"])
            if server is None:
                errors.add(ref_where, "aucun MCPServer de ce nom dans le dépôt")
                continue
            used.add(entry["name"])
            check_regexes(ref_where, entry.get("tools"), errors)
            tools = merge_filter(ref_where, server["spec"].get("tools"), entry.get("tools"), errors)
            refs.append(backend_ref(server, tools))
        out[f"mcptoolset-{name}.yaml"] = [mcp_route(toolset, refs, platform, source)]
    for name, server in servers.items():
        if not server["spec"]["expose"] and name not in used:
            errors.add(f"{server['_file']}: MCPServer/{name}",
                       "expose: false mais aucun MCPToolset ne le référence : il serait inaccessible")
    return out


# --------------------------------------------------------------------------- CLI

def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["validate", "render"])
    parser.add_argument("--crs", required=True, help="répertoire des CR")
    parser.add_argument("--crds", default=HERE.parent / "crds")
    parser.add_argument("--platform", default=HERE / "platform.yaml")
    parser.add_argument("--out", default="rendered")
    parser.add_argument("--source", default="local", help="identifiant du dépôt source (valeur de label)")
    args = parser.parse_args()

    if not pathlib.Path(args.crs).is_dir():
        sys.exit(f"répertoire de CR introuvable : {args.crs}")
    platform = yaml.safe_load(pathlib.Path(args.platform).read_text())
    errors = Errors()
    servers, toolsets = load_crs(args.crs, load_schemas(args.crds), errors)
    rendered = build(servers, toolsets, platform, args.source, errors)

    if errors:
        print(f"{len(errors)} erreur(s) :", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        sys.exit(1)
    print(f"OK : {len(servers)} MCPServer, {len(toolsets)} MCPToolset")
    if args.command == "validate":
        return

    out = pathlib.Path(args.out)
    shutil.rmtree(out, ignore_errors=True)
    (out / "manifests").mkdir(parents=True)
    objects = []
    for filename, docs in sorted(rendered.items()):
        (out / "manifests" / filename).write_text(yaml.safe_dump_all(docs, sort_keys=False, allow_unicode=True))
        for d in docs:
            # Même format que `kubectl get -o name`.
            objects.append(f"{d['kind'].lower()}.{d['apiVersion'].split('/')[0]}/{d['metadata']['name']}")
    # Fichiers lus par les jobs kubectl de la pipeline.
    versions = platform["apiVersions"]
    kinds = [("MCPRoute", versions["mcpRoute"]), ("Backend", versions["backend"]),
             ("BackendTLSPolicy", versions["backendTLSPolicy"])]
    (out / "namespace").write_text(platform["namespace"] + "\n")
    (out / "selector").write_text(f"app.kubernetes.io/managed-by={MANAGED_BY},{SOURCE_LABEL}={args.source}\n")
    (out / "foreign-selector").write_text(
        f"app.kubernetes.io/managed-by={MANAGED_BY},{SOURCE_LABEL}!={args.source}\n")
    (out / "types").write_text(",".join(f"{PLURALS[k]}.{v.split('/')[0]}" for k, v in kinds) + "\n")
    (out / "prune-args").write_text(" ".join(f"--prune-allowlist={v}/{k}" for k, v in kinds) + "\n")
    (out / "objects").write_text("".join(o + "\n" for o in objects))
    print(f"{len(objects)} ressource(s) écrite(s) dans {out / 'manifests'}")


if __name__ == "__main__":
    main()
