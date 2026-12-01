"""Load and validate providers.yaml.

Fails loudly on malformed input. A silently-skipped provider is a silently
missed breaking change, which is the exact failure mode we exist to remove.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml

from depfix.providers.models import FeedSpec, ProviderSpec, SdkPackage
from depfix.sources.models import SourceKind

logger = logging.getLogger(__name__)


class ProviderConfigError(ValueError):
    """providers.yaml is missing or malformed."""


_BUNDLED_PROVIDERS = Path(__file__).resolve().parent.parent / "providers.yaml"


def load_providers_file(path: str | Path) -> list[ProviderSpec]:
    file_path = Path(path)
    if not file_path.exists():
        if _BUNDLED_PROVIDERS.exists():
            file_path = _BUNDLED_PROVIDERS
        else:
            raise FileNotFoundError(f"providers file not found: {file_path}")

    data = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or "providers" not in data:
        raise ProviderConfigError(f"{file_path}: expected a top-level 'providers:' key")

    raw_providers = data["providers"]
    if not isinstance(raw_providers, list) or not raw_providers:
        raise ProviderConfigError(f"{file_path}: 'providers' must be a non-empty list")

    providers: list[ProviderSpec] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw_providers):
        provider = _parse_provider(entry, f"{file_path}: providers[{index}]")
        if provider.id in seen:
            raise ProviderConfigError(f"{file_path}: duplicate provider id {provider.id!r}")
        seen.add(provider.id)
        providers.append(provider)
    return providers


def _parse_provider(entry: Any, where: str) -> ProviderSpec:
    if not isinstance(entry, dict):
        raise ProviderConfigError(f"{where}: must be a mapping")

    provider_id = entry.get("id")
    if not isinstance(provider_id, str) or not provider_id.strip():
        raise ProviderConfigError(f"{where}: 'id' is required and must be a string")

    raw_feeds = entry.get("feeds") or []
    if not isinstance(raw_feeds, list) or not raw_feeds:
        raise ProviderConfigError(f"{where}: at least one feed is required")

    feeds = tuple(
        _parse_feed(raw_feed, f"{where}.feeds[{i}]") for i, raw_feed in enumerate(raw_feeds)
    )

    if "call_site_anchors" in entry:
        raise ProviderConfigError(
            f"{where}: 'call_site_anchors' is no longer supported. Call sites are "
            "derived from each provider's feeds (the old and replacement APIs of "
            "classified changes). Delete the key."
        )
    sdk_packages = _parse_sdk_packages(entry.get("sdk_packages"), where)
    return ProviderSpec(
        id=provider_id.strip(),
        name=str(entry.get("name") or provider_id).strip(),
        feeds=_with_registry_feeds(feeds, sdk_packages),
        sdk_packages=sdk_packages,
        api_version_scheme=_optional_str(entry.get("api_version_scheme")),
        api_base_urls=_str_tuple(entry.get("api_base_urls"), f"{where}.api_base_urls"),
        enabled=bool(entry.get("enabled", True)),
    )


_REGISTRY_FEEDS = {
    "npm": (SourceKind.NPM_DIST_TAG, "package"),
    "pypi": (SourceKind.PYPI_DIST_TAG, "package"),
    "rubygems": (SourceKind.RUBYGEMS_DIST_TAG, "gem"),
}


def _with_registry_feeds(
    feeds: tuple[FeedSpec, ...], sdk_packages: tuple[SdkPackage, ...]
) -> tuple[FeedSpec, ...]:
    """Add a registry version feed for every SDK package that has none.

    Only for providers that already track registry versions for some SDK.

    Version drift is detected from these feeds. Without one, a declared SDK
    (e.g. a gem listed under ``sdk_packages`` but never given a
    ``rubygems_dist_tag`` feed) is scanned but never bumped.
    """
    registry_kinds = {kind for kind, _ in _REGISTRY_FEEDS.values()}
    if not any(f.kind in registry_kinds for f in feeds):
        # The provider tracks versions some other way (or not at all).
        return feeds
    have = {(f.kind, str(f.config.get("package") or f.config.get("gem") or "")) for f in feeds}
    extra: list[FeedSpec] = []
    for sdk in sdk_packages:
        registry = _REGISTRY_FEEDS.get(sdk.ecosystem)
        if registry is None:
            continue
        kind, key = registry
        if (kind, sdk.name) not in have:
            have.add((kind, sdk.name))
            extra.append(FeedSpec(kind=kind, config={key: sdk.name}))
    return feeds + tuple(extra)


def _parse_feed(entry: Any, where: str) -> FeedSpec:
    if not isinstance(entry, dict):
        raise ProviderConfigError(f"{where}: must be a mapping")

    raw_kind = entry.get("kind")
    if not isinstance(raw_kind, str):
        raise ProviderConfigError(f"{where}: 'kind' is required")
    try:
        kind = SourceKind(raw_kind)
    except ValueError:
        valid = ", ".join(sorted(k.value for k in SourceKind))
        raise ProviderConfigError(
            f"{where}: unknown feed kind {raw_kind!r} (valid: {valid})"
        ) from None

    config = {k: v for k, v in entry.items() if k != "kind"}
    return FeedSpec(kind=kind, config=config)


def _parse_sdk_packages(raw: Any, where: str) -> tuple[SdkPackage, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ProviderConfigError(f"{where}.sdk_packages: must be a list")

    packages: list[SdkPackage] = []
    for i, entry in enumerate(raw):
        if isinstance(entry, str):
            packages.append(SdkPackage(name=entry))
        elif isinstance(entry, dict) and isinstance(entry.get("name"), str):
            packages.append(
                SdkPackage(
                    name=entry["name"],
                    ecosystem=str(entry.get("ecosystem") or "npm"),
                )
            )
        else:
            raise ProviderConfigError(
                f"{where}.sdk_packages[{i}]: expected a string or a mapping with 'name'"
            )
    return tuple(packages)


def _str_tuple(raw: Any, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) and x for x in raw):
        raise ProviderConfigError(f"{where}: must be a list of non-empty strings")
    return tuple(raw)


def _optional_str(raw: Any) -> str | None:
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def detect_providers_from_manifests(
    root: Path,
    providers: list[ProviderSpec] | None = None,
) -> list[ProviderSpec]:
    """Return providers whose SDK packages appear in manifests under *root*.

    Loads the default providers file (including the bundled fallback) when
    *providers* is ``None``.
    """
    if providers is None:
        providers = load_providers_file("providers.yaml")

    from depfix.ecosystems.registry import ecosystem_for_registry
    from depfix.scanners.manifest import scan_manifests

    # npm keeps its own lockfile-aware scanner; every other registry is read
    # through its ecosystem's manifest scanner. Packages are matched per
    # registry: PyPI ``stripe`` and npm ``stripe`` are different SDKs.
    by_registry: dict[str, dict[str, ProviderSpec]] = {}
    for p in providers:
        if not p.enabled:
            continue
        for sdk in p.sdk_packages:
            by_registry.setdefault(sdk.ecosystem, {}).setdefault(sdk.name, p)

    found: list[ProviderSpec] = []
    npm = by_registry.pop("npm", {})
    if npm:
        found += [
            npm[m.package] for m in scan_manifests(root, list(npm)).matches if m.package in npm
        ]
    for registry, packages in by_registry.items():
        spec = ecosystem_for_registry(registry)
        if spec is None or spec.scan_dependencies is None:
            continue
        try:
            declared = spec.scan_dependencies(root, list(packages))
        except Exception:
            logger.debug("%s manifest scan failed under %s", registry, root, exc_info=True)
            continue
        found += [packages[d.package] for d in declared if d.package in packages]

    seen_ids: set[str] = set()
    detected: list[ProviderSpec] = []
    for provider in found:
        if provider.id not in seen_ids:
            seen_ids.add(provider.id)
            detected.append(provider)
    return detected
