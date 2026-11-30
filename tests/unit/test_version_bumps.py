"""PyPI and RubyGems declaration bumps keep each declaration's operator style."""

from __future__ import annotations

from pathlib import Path

import pytest

from depfix.ecosystems.version_bumps import (
    bump_pypi_declarations,
    bump_ruby_declarations,
    drift_declaration_bumps,
    rewrite_pep440,
    rewrite_poetry,
    rewrite_ruby_clause,
)


@pytest.mark.parametrize(
    ("spec", "target", "expected"),
    [
        ("==1.2.0", "1.4.3", "==1.4.3"),
        (">=1.0", "1.4.3", ">=1.4.3"),
        (">=1.0,<2", "1.4.3", ">=1.4.3,<2"),
        (">=1.0,<2", "2.3.0", ">=2.3.0,<3"),
        (">=1.0, <1.5", "1.6.2", ">=1.6.2, <1.7"),
        ("~=1.2", "1.4.3", "~=1.4"),
        ("~=1.2.0", "2.0.1", "~=2.0.1"),
        ("==1.2.*", "1.4.3", "==1.4.*"),
        ("!=1.3,>=1.0", "1.4", "!=1.3,>=1.4"),
        (">1.0", "1.4", ">=1.4"),
        ("<=1.9", "2.1", "<=2.1"),
        # Already at or past the target: never downgraded.
        (">=7.20", "7.19.0", None),
        ("==2.0.0", "1.9.0", None),
        ("<3", "2.5", None),
    ],
)
def test_rewrite_pep440(spec: str, target: str, expected: str | None) -> None:
    assert rewrite_pep440(spec, target) == expected


@pytest.mark.parametrize(
    ("spec", "target", "expected"),
    [
        ("^1.2.0", "1.4.3", "^1.4.3"),
        ("~1.2", "1.4", "~1.4"),
        ("1.2", "2.0", "2.0"),
        (">=1,<2", "2.5", ">=2.5,<3"),
        ("*", "2.0", None),
    ],
)
def test_rewrite_poetry(spec: str, target: str, expected: str | None) -> None:
    assert rewrite_poetry(spec, target) == expected


@pytest.mark.parametrize(
    ("clause", "target", "expected"),
    [
        ("~> 1.2", "2.0.1", "~> 2.0"),
        ("~> 1.2.3", "1.4.0", "~> 1.4.0"),
        (">= 1.0", "2.1", ">= 2.1"),
        ("1.2.3", "1.4.0", "1.4.0"),
        ("= 1.0", "1.1", "= 1.1"),
        ("< 3", "3.2", "< 4"),
        ("< 3", "2.9", None),
    ],
)
def test_rewrite_ruby_clause(clause: str, target: str, expected: str | None) -> None:
    assert rewrite_ruby_clause(clause, target) == expected


def test_requirements_files_anywhere_keep_markers_and_comments(tmp_path: Path) -> None:
    (tmp_path / "requirements").mkdir()
    (tmp_path / "requirements" / "base.txt").write_text(
        'anthropic[bedrock]>=0.40,<1 ; python_version >= "3.9"  # llm\nrich==13.0\n'
    )
    (tmp_path / "requirements-dev.in").write_text("Anthropic==0.40.0\n")

    plan = bump_pypi_declarations(tmp_path, "anthropic", "0.75.0")

    fixed = {b.manifest_relpath: b.fixed_content for b in plan.bumps}
    assert fixed["requirements/base.txt"] == (
        'anthropic[bedrock]>=0.75.0,<1 ; python_version >= "3.9"  # llm\nrich==13.0\n'
    )
    assert fixed["requirements-dev.in"] == "Anthropic==0.75.0\n"


def test_pyproject_pep621_optional_and_poetry_inline_table(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\n"
        'name = "openai"\n'
        'dependencies = ["openai>=1.0,<2", "rich"]\n'
        "[project.optional-dependencies]\n"
        'llm = ["openai[datalib]~=1.2"]\n'
        "[tool.poetry.group.dev.dependencies]\n"
        'openai = { version = "^1.2", optional = true }\n'
        'python = "^3.12"\n'
    )

    (bump,) = bump_pypi_declarations(tmp_path, "openai", "2.1.0").bumps

    assert bump.fixed_content == (
        "[project]\n"
        'name = "openai"\n'
        'dependencies = ["openai>=2.1.0,<3", "rich"]\n'
        "[project.optional-dependencies]\n"
        'llm = ["openai[datalib]~=2.1"]\n'
        "[tool.poetry.group.dev.dependencies]\n"
        'openai = { version = "^2.1.0", optional = true }\n'
        'python = "^3.12"\n'
    )


def test_pipfile(tmp_path: Path) -> None:
    (tmp_path / "Pipfile").write_text('[packages]\nstripe = "==7.0.0"\nflask = "*"\n')

    (bump,) = bump_pypi_declarations(tmp_path, "stripe", "8.1.0").bumps

    assert bump.fixed_content == '[packages]\nstripe = "==8.1.0"\nflask = "*"\n'


def test_unversioned_python_declaration_is_explained(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("anthropic\n")

    plan = bump_pypi_declarations(tmp_path, "anthropic", "0.75.0")

    assert plan.bumps == []
    assert "without a version range" in plan.declines[0]


def test_gemfile_and_gemspec(tmp_path: Path) -> None:
    (tmp_path / "Gemfile").write_text(
        "source 'https://rubygems.org'\n"
        "gem 'stripe', '~> 5.0', require: false\n"
        'gem "twilio-ruby", ">= 5.0", "< 7"\n'
        "gem 'rails'\n"
    )
    (tmp_path / "app.gemspec").write_text(
        'Gem::Specification.new do |spec|\n  spec.add_dependency("stripe", "~> 5.2")\nend\n'
    )

    plan = bump_ruby_declarations(tmp_path, "stripe", "8.3.0")
    fixed = {b.manifest_relpath: b.fixed_content for b in plan.bumps}

    assert "gem 'stripe', '~> 8.3', require: false\n" in fixed["Gemfile"]
    assert 'spec.add_dependency("stripe", "~> 8.3")' in fixed["app.gemspec"]

    (twilio,) = bump_ruby_declarations(tmp_path, "twilio-ruby", "7.2.0").bumps
    assert 'gem "twilio-ruby", ">= 7.2.0", "< 8"\n' in twilio.fixed_content


def test_gemspec_is_only_widened(tmp_path: Path) -> None:
    (tmp_path / "lib.gemspec").write_text(
        "spec.add_dependency 'stripe', '>= 5.0', '< 9'\nspec.add_dependency 'faraday', '~> 1.0'\n"
    )

    assert bump_ruby_declarations(tmp_path, "stripe", "8.3.0").bumps == []
    (faraday,) = bump_ruby_declarations(tmp_path, "faraday", "2.9.0").bumps
    assert "spec.add_dependency 'faraday', '~> 2.9'" in faraday.fixed_content


def test_gem_without_constraint_is_explained(tmp_path: Path) -> None:
    (tmp_path / "Gemfile").write_text("gem 'stripe'\n")

    plan = bump_ruby_declarations(tmp_path, "stripe", "8.3.0")

    assert plan.bumps == []
    assert "without a version constraint" in plan.declines[0]


def test_drift_review_policy_crosses_a_major_and_flags_it(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("openai==1.2.0\n")

    result = drift_declaration_bumps(tmp_path, "python", "openai", "1.2.0", "2.0.0", "review_pr")

    assert [b.new_range for b in result.bumps] == ["==2.0.0"]
    assert result.cross_major


def test_drift_automatic_policy_stays_within_the_major(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("openai==1.2.0\n")

    result = drift_declaration_bumps(tmp_path, "python", "openai", "1.2.0", "2.0.0", "automatic")

    assert result.bumps == []
    assert "crosses a major boundary" in result.declines[0]


@pytest.mark.parametrize(
    ("declared", "feed", "expected"),
    [
        ("==9.0.0", "9.13.0", "9.0.0"),
        ("= 9.0", "9.13.0", "9.0.0"),
        (">=7.0,<8", "17.1.0", "7.0.0"),
        ("~> 5.0", "21.1.0", "5.0.0"),
        ("~> 7.0, < 7.5", "7.13.1", "7.0.0"),
        ("^1.2", "2.0.0", "1.2.0"),
        ("~=1.4", "2.1.0", "1.4.0"),
        # A range that already admits the feed version proves nothing.
        (">=1.0", "1.5.0", None),
        ("~> 7.0", "7.13.1", None),
        ("^1.2", "1.9.0", None),
        ("<2", "3.0.0", None),
    ],
)
def test_observed_floor(declared: str, feed: str, expected: str | None) -> None:
    from depfix.ecosystems.version_bumps import observed_floor

    assert observed_floor(declared, feed) == expected


def test_rubygems_release_age_lookup() -> None:
    import httpx

    from depfix.sources.release_age import version_published_at

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/versions/stripe.json"
        return httpx.Response(
            200,
            json=[
                {"number": "21.1.0", "created_at": "2026-11-19T03:50:24.361Z"},
                {"number": "21.0.0", "created_at": "2026-10-01T00:00:00.000Z"},
            ],
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        published = version_published_at(
            http,
            ecosystem="rubygems",
            package="stripe",
            version="21.1.0",
            npm_registry_url="https://registry.npmjs.org",
            pypi_registry_url="https://pypi.org",
        )

    assert published is not None and published.isoformat().startswith("2026-11-19T03:50:24")


def test_every_sdk_package_gets_a_registry_feed(tmp_path: Path) -> None:
    from depfix.providers.loader import load_providers_file
    from depfix.sources.models import SourceKind

    (tmp_path / "providers.yaml").write_text(
        "providers:\n"
        "  - id: twilio\n"
        "    sdk_packages:\n"
        "      - {name: twilio, ecosystem: npm}\n"
        "      - {name: twilio-ruby, ecosystem: rubygems}\n"
        "    feeds:\n"
        "      - {kind: npm_dist_tag, package: twilio}\n"
    )

    (provider,) = load_providers_file(tmp_path / "providers.yaml")
    feeds = {(f.kind, f.config.get("package") or f.config.get("gem")) for f in provider.feeds}

    assert (SourceKind.RUBYGEMS_DIST_TAG, "twilio-ruby") in feeds
    assert len([f for f in provider.feeds if f.kind is SourceKind.NPM_DIST_TAG]) == 1


def test_package_json_bump_is_a_one_line_diff(tmp_path: Path) -> None:
    from depfix.codemods.lockfile import build_upgrade_manifest_bumps

    original = (
        '{\n  "name": "app",\n  "scripts": {\n    "start": "node ."\n  },\n'
        '  "dependencies": {\n    "openai": "6.49.0",\n    "express": "^4.18.2"\n  }\n}\n'
    )
    (tmp_path / "package.json").write_text(original)

    (bump,) = build_upgrade_manifest_bumps(tmp_path, "openai", "7.65.0").bumps

    assert bump.fixed_content == original.replace('"6.49.0"', '"7.65.0"')
