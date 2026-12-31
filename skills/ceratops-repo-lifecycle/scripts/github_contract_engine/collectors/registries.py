"""Collect read-only registry metadata for contract evaluation."""

from __future__ import annotations

import re
import shlex
import xml.etree.ElementTree as ET
import urllib.parse
import urllib.error
import urllib.request
from typing import Any, Callable

from ..github_api import http_json, run_gh_api


def _record(
    fetch: Callable[[], Any], url: str, project: Callable[[Any], dict[str, Any]]
) -> dict[str, Any]:
    try:
        payload = fetch()
        return {"ok": True, "url": url, **project(payload)}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "url": url, "status": exc.code, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "url": url, "error": str(exc)}


def _pypi(name: str, *, host: str = "pypi.org") -> dict[str, Any]:
    if host not in {"pypi.org", "test.pypi.org"}:
        raise ValueError("Unsupported PyPI registry")
    url = f"https://{host}/pypi/{urllib.parse.quote(name, safe='')}/json"
    return _record(
        lambda: http_json(url),
        url,
        lambda data: {
            "name": data.get("info", {}).get("name"),
            "version": data.get("info", {}).get("version"),
            "metadata": {
                key: data["info"].get(key)
                for key in ("summary", "requires_python", "license_expression", "project_urls")
            },
            "files": [
                {"filename": item["filename"], "url": item["url"],
                 "sha256": item.get("digests", {}).get("sha256")}
                for item in data.get("urls", [])
                if item.get("filename") and str(item.get("url", "")).startswith("https://")
                and not item.get("yanked")
            ],
        },
    )


def _npm(name: str) -> dict[str, Any]:
    url = f"https://registry.npmjs.org/{urllib.parse.quote(name, safe='@')}"
    return _record(
        lambda: http_json(url),
        url,
        lambda data: {
            "name": data.get("name"),
            "version": data["dist-tags"]["latest"],
            "metadata": {"description": data.get("description"), "license": data.get("license")},
            "files": [
                {"url": dist["tarball"], "integrity": dist.get("integrity")}
                for dist in [data["versions"][data["dist-tags"]["latest"]].get("dist", {})]
                if str(dist.get("tarball", "")).startswith("https://")
            ],
        },
    )


def _dockerhub(name: str) -> dict[str, Any]:
    clean = (
        re.sub(r"^(?:(?:registry-1\.)?docker\.io/|hub\.docker\.com/)?", "", name)
        .split("@", 1)[0]
        .split(":", 1)[0]
    )
    namespace, repository = clean.split("/", 1) if "/" in clean else ("library", clean)
    repo_url = f"https://hub.docker.com/v2/namespaces/{urllib.parse.quote(namespace)}/repositories/{urllib.parse.quote(repository)}"
    tags_url = f"{repo_url}/tags?page_size=1&ordering=last_updated"
    return _record(
        lambda: (http_json(repo_url), http_json(tags_url)),
        f"https://hub.docker.com/r/{namespace}/{repository}",
        lambda values: {
            "name": clean,
            "description": values[0].get("description"),
            "last_updated": values[0].get("last_updated"),
            "version": (values[1].get("results") or [{}])[0].get("name"),
            "files": (values[1].get("results") or [{}])[0].get("images", []),
        },
    )


def _maven(name: str) -> dict[str, Any]:
    group, artifact = name.split(":", 1)
    query = urllib.parse.quote(f'g:"{group}" AND a:"{artifact}"')
    url = f"https://search.maven.org/solrsearch/select?q={query}&rows=1&wt=json"
    return _record(
        lambda: http_json(url),
        url,
        lambda data: {
            "coordinate": name,
            "version": (data["response"]["docs"] or [{}])[0].get("latestVersion"),
            "files": (data["response"]["docs"] or [{}])[0].get("ec", []),
            "status": 200 if data["response"]["docs"] else 404,
            "ok": bool(data["response"]["docs"]),
        },
    )


def _nuget(name: str) -> dict[str, Any]:
    url = f"https://api.nuget.org/v3-flatcontainer/{urllib.parse.quote(name.lower())}/index.json"
    return _record(
        lambda: http_json(url),
        url,
        lambda data: {
            "name": name, "version": data["versions"][-1],
            "files": [
                {"url": f"{url.removesuffix('index.json')}{version}/{urllib.parse.quote(name.lower())}.{version}.nupkg"}
                for version in [data["versions"][-1]]
            ],
        },
    )


def _crates(name: str) -> dict[str, Any]:
    url = f"https://crates.io/api/v1/crates/{urllib.parse.quote(name)}"
    return _record(
        lambda: http_json(url),
        url,
        lambda data: {
            "name": name,
            "version": data.get("crate", {}).get("newest_version"),
            "files": [
                {"url": "https://crates.io" + item["dl_path"], "sha256": item.get("checksum")}
                for item in data.get("versions", [])
                if item.get("num") == data["crate"]["newest_version"] and item.get("dl_path")
                and not item.get("yanked")
            ],
        },
    )


def _rubygems(name: str) -> dict[str, Any]:
    url = f"https://rubygems.org/api/v1/gems/{urllib.parse.quote(name)}.json"
    return _record(
        lambda: http_json(url),
        url,
        lambda data: {
            "name": data.get("name"), "version": data.get("version"),
            "files": [{"url": data["gem_uri"], "sha256": data.get("sha")}] if data.get("gem_uri") else [],
        },
    )


def _powershell(name: str) -> dict[str, Any]:
    escaped = name.replace("'", "''")
    url = f"https://www.powershellgallery.com/api/v2/Packages?$filter=Id%20eq%20'{urllib.parse.quote(escaped)}'&$orderby=Version%20desc&$top=1"
    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": "ceratops-github-contract-validator"}
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8")
        # OData returns HTTP 200 for an empty feed; resolution requires the
        # requested package entry, not only a successful registry query.
        entry = ET.fromstring(body).find("{*}entry")
        entry_present = entry is not None
        content = entry.find("{*}content") if entry is not None else None
        version = entry.findtext(".//{*}Version") if entry is not None else None
        return {
            "ok": entry_present,
            "status": 200 if entry_present else 404,
            "version": version,
            "files": [{"url": content.get("src")}] if content is not None and content.get("src") else [],
            "query_succeeded": True,
            "url": url,
            "name": name,
            "entry_present": entry_present,
        }
    except Exception as exc:
        return {
            "ok": False,
            "query_succeeded": False,
            "status": getattr(exc, "code", None),
            "url": url,
            "name": name,
            "error": str(exc),
        }


FETCHERS: dict[str, tuple[str, Callable[[str], dict[str, Any]]]] = {
    "pypi_python_package": ("pypi", _pypi),
    "npm_package": ("npm", _npm),
    "docker_oci_image": ("dockerhub", _dockerhub),
    "maven_package": ("maven", _maven),
    "gradle_maven_package": ("maven", _maven),
    "nuget_package": ("nuget", _nuget),
    "crates_package": ("crates", _crates),
    "rubygems_package": ("rubygems", _rubygems),
    "powershell_gallery_module": ("powershell_gallery", _powershell),
}


# Match package pages for the publisher in this job only. The URL supplies an
# identity, never a network endpoint. Registry clients own the allowed hosts.
PACKAGE_PAGES = {
    "pypi_python_package": ("pypi.org", r"(?:p|project|pypi)/([\w.-]+)(?:/[^/?#]+)?"),
    "npm_package": ("npmjs.com", r"package/((?:@[\w.-]+/)?[\w.-]+)"),
    "crates_package": ("crates.io", r"crates/([\w-]+)"),
    "rubygems_package": ("rubygems.org", r"gems/([\w.-]+)"),
    "nuget_package": ("nuget.org", r"packages/([\w.-]+)(?:/[^/?#]+)?"),
    "powershell_gallery_module": ("powershellgallery.com", r"packages/([\w.-]+)(?:/[^/?#]+)?"),
    "maven_package": ("central.sonatype.org", r"artifact/([\w.-]+/[\w.-]+)"),
    "gradle_maven_package": ("central.sonatype.org", r"artifact/([\w.-]+/[\w.-]+)"),
}


def _publication_identities(
    kind: str, arguments: str, environment: str, options: dict[str, Any],
    variables: dict[str, Any], repository: str,
) -> list[tuple[str, str, str]]:
    """Resolve publication coordinates from this operation, never a local manifest."""
    try:
        args = shlex.split(arguments, comments=True)
    except ValueError:
        return []
    flags = {}
    for index, arg in enumerate(args):
        if arg.startswith("-"):
            key, separator, value = arg.partition("=")
            flags[key] = value if separator else next(iter(args[index + 1:index + 2]), "")
    if kind in {"github_release_binary", "github_pages_site"}:
        target = options.get("repository") or flags.get("--repo") or flags.get("-R") or variables.get("GH_REPO") or repository
        # GitHub supplies the caller's owner/name, including in reusable workflows.
        # shlex removes quoting, so require an expandable shell token in the original text.
        if (
            kind == "github_release_binary"
            and target == flags.get("--repo") == "$GITHUB_REPOSITORY"
            and "GITHUB_REPOSITORY" not in variables
            and re.search(r'(?:^|\s)--repo(?:=|\s+)(?:"\$GITHUB_REPOSITORY"|\$GITHUB_REPOSITORY)(?=\s|$)', arguments)
        ):
            target = repository
        if str(target).casefold() != repository.casefold():
            return []
        return [(kind, "github.com", repository)]
    if kind == "docker_oci_image":
        tags = str(options.get("tags") or next((arg for arg in args if not arg.startswith("-")), ""))
        images: set[tuple[str, str, str]] = set()
        for tag in re.split(r"[,\s]+", tags.strip()):
            image = tag.partition("@")[0].partition(":")[0]
            if not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", image):
                return []
            first, _, name = image.partition("/")
            if first == "ghcr.io":
                if not name.casefold().startswith(repository.partition("/")[0].casefold() + "/"):
                    return []
                images.add(("github_container_registry_image", first, name))
            elif first in {"docker.io", "registry-1.docker.io"}:
                images.add((kind, "docker.io", name))
            elif "." not in first:
                images.add((kind, "docker.io", image))
            else:
                return []
        return sorted(images)
    if kind not in PACKAGE_PAGES:
        return []
    # A package page cannot override an explicit upload endpoint. An unknown
    # registry must not cause a query to a similarly named public package.
    override = str(
        options.get("repository-url") or options.get("repository_url") or options.get("registry") or options.get("registry-url")
        or flags.get("--repository-url") or flags.get("--publish-url") or flags.get("--registry")
        or flags.get("--source") or (flags.get("-s") if kind == "nuget_package" else None) or flags.get("-Repository") or flags.get("--repository")
        or variables.get("TWINE_REPOSITORY_URL") or variables.get("UV_PUBLISH_URL")
        or variables.get("NPM_CONFIG_REGISTRY") or variables.get("npm_config_registry")
        or variables.get("TWINE_REPOSITORY") or ""
    ).lower().rstrip("/")
    host, pattern = PACKAGE_PAGES[kind]
    try:
        page = urllib.parse.urlsplit(environment)
        page_host = (page.hostname or "").lower().removeprefix("www.")
    except ValueError:
        return []
    owner = repository.partition("/")[0].lower()
    github_registry = {
        "npm_package": ("npm.pkg.github.com", "npm", ""),
        "nuget_package": ("nuget.pkg.github.com", "nuget", f"/{owner}/index.json"),
    }.get(kind)
    if github_registry:
        github_host, package_type, suffix = github_registry
        endpoint = f"https://{github_host}{suffix}"
        if override == endpoint or page_host == "github.com":
            if not owner or (override and override != endpoint):
                return []
            host = github_host
            kind = f"github_packages_{package_type}"
            pattern = rf"(?:orgs|users)/{re.escape(owner)}/packages/{package_type}/package/([\w.-]+)"
            if environment and page_host != "github.com":
                return []
            page_host = host
            override = ""
    if page_host == "test.pypi.org" and kind == "pypi_python_package":
        host = page_host
    if environment and (page.scheme != "https" or page_host != host):
        return []
    match = re.fullmatch(pattern, urllib.parse.unquote(page.path).strip("/"), re.I)
    if github_registry and host == github_registry[0] and environment and not match:
        return []
    name = match[1] if match else ""
    if kind in {"maven_package", "gradle_maven_package"}:
        name = name.replace("/", ":")
    explicit = str(options.get("package-name") or "")
    if kind == "crates_package":
        explicit = flags.get("--package") or flags.get("-p") or explicit
    if kind == "powershell_gallery_module":
        explicit = flags.get("-Name") or explicit
    if kind == "github_packages_npm":
        if explicit and not explicit.lower().startswith(f"@{owner}/"):
            return []
        explicit = explicit.partition("/")[2]
    if kind == "github_packages_nuget" and "/" in explicit:
        return []
    if explicit:
        if name and name.casefold() != explicit.casefold():
            return []
        name = explicit
    if not name or not re.fullmatch(r"(?:@[\w.-]+/)?[\w.-]+(?::[\w.-]+)?", name):
        return []
    if kind in {"maven_package", "gradle_maven_package"} and ":" not in name:
        return []
    if override:
        allowed = {
            "pypi.org": {"https://upload.pypi.org/legacy", "pypi"},
            "test.pypi.org": {"https://test.pypi.org/legacy", "testpypi"},
            "npmjs.com": {"https://registry.npmjs.org"},
            "nuget.org": {"https://api.nuget.org/v3/index.json"},
            "crates.io": {"crates-io"},
            "powershellgallery.com": {"psgallery"},
        }
        if override not in allowed.get(host, set()):
            return []
    elif host == "test.pypi.org":
        return []
    return [(kind, host, name)]


def collect_registries(
    parameters: dict[str, Any],
    local: dict[str, Any],
    artifact_types: list[str],
    rules: list[dict[str, Any]],
    repository: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fetch selected identities once and retain each artifact type that owns them."""

    publication = (repository or {}).get("publication", {})
    # A single package may be published to both PyPI and TestPyPI.
    identities = {
        (str(item["artifact_type"]), str(item.get("registry") or "").lower(),
         str(item.get("package_or_image_name") or item.get("name")))
        for item in publication.get("destinations", parameters.get("artifact_contracts", []))
        if isinstance(item, dict) and item.get("artifact_type") in artifact_types
        and (item.get("package_or_image_name") or item.get("name"))
    }
    needed_paths = {
        str(assertion.get("path", ""))
        for rule in rules
        for assertion in rule.get("assertions", [])
    }
    live_metadata_needed = "/artifact/live_metadata/all_resolved" in needed_paths
    github_types = {
        "github_container_registry_image": "container",
        "github_packages_container": "container",
        "github_packages_npm": "npm",
        "github_packages_maven": "maven",
        "github_packages_gradle": "maven",
        "github_packages_nuget": "nuget",
        "github_packages_rubygems": "rubygems",
    }
    github_results: list[dict[str, Any]] = []
    state: dict[str, Any] = {name: {} for name, _fetcher in FETCHERS.values()}
    state["github_packages"] = {}
    for artifact_type, host, name in sorted(identities):
        package_type = "container" if host == "ghcr.io" else github_types.get(artifact_type)
        registry, fetcher = FETCHERS.get(artifact_type, (artifact_type, None))
        key = f"{host}/{name}" if host == "test.pypi.org" else name
        if package_type:
            registry = "github_packages"
            owner = str(parameters["owner"])
            package = re.sub(
                rf"^(?:ghcr\.io/)?@?(?:{re.escape(owner)}/)?", "", name, flags=re.IGNORECASE,
            ).split(":", 1)[0].split("@sha256", 1)[0]
            key = f"{package_type}/{package}"
        elif artifact_type == "docker_oci_image" and host not in {
            "docker.io", "hub.docker.com", "registry-1.docker.io", "dockerhub",
        }:
            fetcher = None
        if not live_metadata_needed and not any(
            path.startswith(f"/registries/{registry}") for path in needed_paths
        ):
            continue
        packages = state.setdefault(registry, {})
        if key in packages:
            packages[key]["artifact_types"].append(artifact_type)
            continue
        result: dict[str, Any]
        if package_type:
            # Query this package's versions. A sibling package in the same
            # organization is not evidence that this image can be pulled.
            owner_info = (repository or {}).get("repo", {}).get("owner") or {}
            route = "orgs" if str(owner_info.get("type")).lower() == "organization" else "users"
            endpoint = f"/{route}/{owner}/packages/{package_type}/{urllib.parse.quote(package, safe='')}/versions?per_page=100"
            response = run_gh_api("GET", endpoint, paginate=True)
            github_results.append(response.state())
            versions = [item for item in response.data if isinstance(item, dict) and item.get("name")] if (
                response.ok and isinstance(response.data, list)
            ) else []
            _, version = max(
                ((str(item.get("created_at") or ""), str(item["name"])) for item in versions),
                default=("", ""),
            )
            result = {
                "ok": bool(version), "url": endpoint, "status": response.status,
                "message": response.message, "name": name, "version": version,
                "files": [{"image": f"ghcr.io/{owner}/{package}@{version}"}]
                if package_type == "container" and version else [],
            }
        elif fetcher:
            result = _pypi(name, host=host) if host == "test.pypi.org" else fetcher(name)
        else:
            result = {"ok": False, "error": f"No metadata reader for {artifact_type} at {host or 'unspecified registry'}."}
        # Inspect published distribution links without downloading or executing packages.
        if publication and result.get("ok"):
            actual = str(result.get("name") or result.get("coordinate") or "")
            if registry == "pypi":
                matches = re.sub(r"[-_.]+", "-", actual.casefold()) == re.sub(r"[-_.]+", "-", name.casefold())
            else:
                matches = actual.casefold() == name.casefold()
            # GitHub's package versions API returns version records, not download URLs.
            requires_files = registry != "github_packages" or package_type == "container"
            if not matches or not result.get("version") or (requires_files and not result.get("files")):
                result.update(ok=False, problem="Published name, version or downloadable files missing or mismatched")
        packages[key] = {**result, "artifact_types": [artifact_type]}
    for registry, values in state.items():
        state[registry] = {
            "packages": values,
            "identity_count": len(values),
            "failed": [name for name, metadata in values.items() if not metadata.get("ok")],
            "all_resolved": bool(values) and all(metadata.get("ok") for metadata in values.values()),
        }
    state["github_packages"]["responses"] = github_results
    return state
