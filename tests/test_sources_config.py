from __future__ import annotations

from pathlib import Path

import pytest

from radar.core.collect.config import (
    GitHubReleasesSource,
    RssSource,
    load_sources_file,
    parse_duration,
    source_options,
)
from radar.core.errors import ConfigError

VALID_YAML = """\
version: 1
sources:
  - id: hn-frontpage
    title: Hacker News
    adapter: rss
    endpoint: https://news.ycombinator.com/rss
    poll_interval: 30m
    tags: [ai, devops]
    enabled: true

  - id: radar-releases
    title: Radar releases
    adapter: github_releases
    endpoint: https://api.github.com/repos/SlvBz-sys/radar
    poll_interval: 6h
    options:
      include_prereleases: false
      max_pages: 2
      token_env: GITHUB_TOKEN
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "sources.yaml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("value", "expected"),
    [("5m", 300), ("30m", 1800), ("6h", 21600), ("7d", 604800)],
)
def test_parse_duration_valid(value: str, expected: int) -> None:
    assert parse_duration(value) == expected


@pytest.mark.parametrize("value", ["", "30", "4m", "8d", "1w", "abc", "30 m", "-5m"])
def test_parse_duration_invalid(value: str) -> None:
    with pytest.raises(ValueError):
        parse_duration(value)


def test_load_valid_sources_file(tmp_path: Path) -> None:
    parsed = load_sources_file(_write(tmp_path, VALID_YAML))
    assert parsed.version == 1
    assert len(parsed.sources) == 2

    rss, github = parsed.sources
    assert isinstance(rss, RssSource)
    assert rss.id == "hn-frontpage"
    assert rss.adapter == "rss"
    assert str(rss.endpoint) == "https://news.ycombinator.com/rss"
    assert rss.tags == ["ai", "devops"]
    assert rss.poll_interval == "30m"
    assert rss.poll_interval_seconds == 1800
    assert source_options(rss) == {}

    assert isinstance(github, GitHubReleasesSource)
    assert github.id == "radar-releases"
    assert github.poll_interval_seconds == 21600
    assert github.endpoint.host == "api.github.com"
    assert source_options(github) == {
        "include_prereleases": False,
        "max_pages": 2,
        "token_env": "GITHUB_TOKEN",
    }


def test_defaults_and_empty_file(tmp_path: Path) -> None:
    parsed = load_sources_file(_write(tmp_path, ""))
    assert parsed.sources == []

    parsed = load_sources_file(
        _write(
            tmp_path,
            "sources:\n"
            "  - id: example\n"
            "    title: Example\n"
            "    adapter: rss\n"
            "    endpoint: https://example.com/feed\n",
        )
    )
    assert len(parsed.sources) == 1
    source = parsed.sources[0]
    assert isinstance(source, RssSource)
    assert source.enabled is True
    assert source.poll_interval_seconds == 1800
    assert source.tags == []


def test_github_options_defaults(tmp_path: Path) -> None:
    parsed = load_sources_file(
        _write(
            tmp_path,
            "sources:\n"
            "  - id: gh\n"
            "    title: GitHub\n"
            "    adapter: github_releases\n"
            "    endpoint: https://api.github.com/repos/a/b\n",
        )
    )
    source = parsed.sources[0]
    assert isinstance(source, GitHubReleasesSource)
    assert source_options(source) == {
        "include_prereleases": False,
        "max_pages": 3,
        "token_env": "GITHUB_TOKEN",
    }


@pytest.mark.parametrize(
    "content",
    [
        "version: 2\nsources: []\n",
        "version: 1\nunknown: true\n",
        "- not a mapping\n",
        "version: [broken\n",
        # duplicate ids
        "sources:\n"
        "  - {id: dup, title: A, adapter: rss, endpoint: 'https://a.example/f'}\n"
        "  - {id: dup, title: B, adapter: rss, endpoint: 'https://b.example/f'}\n",
        # bad id
        "sources:\n  - {id: Bad Id, title: A, adapter: rss, endpoint: 'https://a.example/f'}\n",
        # bad tag / duplicate tag
        "sources:\n  - {id: a, title: A, adapter: rss, endpoint: 'https://a.example/f', tags: [Bad]}\n",
        "sources:\n  - {id: a, title: A, adapter: rss, endpoint: 'https://a.example/f', tags: [ai, ai]}\n",
        # bad interval
        "sources:\n  - {id: a, title: A, adapter: rss, endpoint: 'https://a.example/f', poll_interval: 4m}\n",
        "sources:\n  - {id: a, title: A, adapter: rss, endpoint: 'https://a.example/f', poll_interval: 8d}\n",
        # unknown adapter / field
        "sources:\n  - {id: a, title: A, adapter: nope, endpoint: 'https://a.example/f'}\n",
        "sources:\n  - {id: a, title: A, adapter: rss, endpoint: 'https://a.example/f', extra: 1}\n",
        # invalid github endpoint
        "sources:\n  - {id: a, title: A, adapter: github_releases, endpoint: 'http://api.github.com/repos/a/b'}\n",
        "sources:\n  - {id: a, title: A, adapter: github_releases, endpoint: 'https://api.github.com/users/a'}\n",
        # bad github options
        "sources:\n"
        "  - {id: a, title: A, adapter: github_releases, endpoint: 'https://api.github.com/repos/a/b', options: {max_pages: 0}}\n",
        "sources:\n"
        "  - {id: a, title: A, adapter: github_releases, endpoint: 'https://api.github.com/repos/a/b', options: {token_env: 'bad-name'}}\n",
    ],
)
def test_invalid_sources_config(tmp_path: Path, content: str) -> None:
    with pytest.raises(ConfigError):
        load_sources_file(_write(tmp_path, content))


def test_missing_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Cannot read sources config"):
        load_sources_file(tmp_path / "missing.yaml")
