from __future__ import annotations

from pathlib import Path

import pytest

from radar.core.errors import ConfigError
from radar.modules.processing.taxonomy import (
    extract_versions,
    load_taxonomy,
    match_entities,
    match_topics,
)
from radar.modules.processing.text import load_stopwords, tokenize

MODULE_DIR = Path(__file__).resolve().parents[1] / "src" / "radar" / "modules" / "processing"


@pytest.fixture(scope="module")
def stopwords() -> frozenset[str]:
    return load_stopwords(MODULE_DIR / "stopwords.yaml")


@pytest.fixture(scope="module")
def taxonomy(stopwords: frozenset[str]):  # type: ignore[no-untyped-def]
    return load_taxonomy(MODULE_DIR / "taxonomy.yaml", stopwords)


def test_taxonomy_loads_expected_topics_and_products(taxonomy) -> None:  # type: ignore[no-untyped-def]
    topic_ids = {topic.id for topic in taxonomy.topics}
    assert "ai-models" in topic_ids
    assert "proxmox-virtualization" in topic_ids
    assert "windows-server" in topic_ids
    assert "patches" in topic_ids
    assert "proxmox" in taxonomy.product_by_key
    assert "ollama" in taxonomy.product_by_key
    assert taxonomy.contours["ai"] == "AI и технологии"
    assert taxonomy.source_product_hints["github-ollama"] == ("ollama",)


def test_match_topics_by_keywords_and_source_tags(taxonomy, stopwords) -> None:  # type: ignore[no-untyped-def]
    tokens = tokenize(
        "OpenAI releases GPT model with stronger reasoning benchmark results",
        stopwords,
    )
    topics = {item.topic_id: item for item in match_topics(tokens, taxonomy, ())}
    assert "ai-models" in topics
    assert "ai-research" in topics
    assert "ai-models" in topics and topics["ai-models"].confidence >= 0.4
    assert "gpt" in topics["ai-models"].matched_terms

    # Source tag is only a weak hint when no keyword matches.
    patch_topics = {
        item.topic_id: item for item in match_topics(("unrelated",), taxonomy, ("patches",))
    }
    assert patch_topics["patches"].confidence == 0.25
    assert "source:patches" in patch_topics["patches"].matched_terms

    assert match_topics(("completely", "unrelated", "words"), taxonomy, ()) == ()


def test_match_entities_aliases_and_source_hints(taxonomy, stopwords) -> None:  # type: ignore[no-untyped-def]
    tokens = tokenize("Proxmox VE adds ZFS snapshots and Docker Compose support", stopwords)
    entities = {item.entity_key: item for item in match_entities(tokens, taxonomy, "random-source")}
    assert {"proxmox", "zfs", "docker-compose"} <= set(entities)
    assert entities["proxmox"].display_name == "Proxmox VE"
    assert entities["proxmox"].entity_type == "platform"

    hinted = match_entities(("something", "entirely", "different"), taxonomy, "github-ollama")
    assert [item.entity_key for item in hinted] == ["ollama"]
    assert hinted[0].confidence == 0.35


def test_extract_versions_near_products(taxonomy) -> None:
    versions = extract_versions(
        "Proxmox VE 9.0 released",
        "This release brings LXC improvements and ZFS fixes.",
        taxonomy,
        ["proxmox"],
    )
    assert [(item.product_key, item.version) for item in versions] == [("proxmox", "9.0")]

    versions = extract_versions(
        "v0.30.8",
        "Fixed `ollama launch` selecting a wrong provider in some cases.",
        taxonomy,
        ["ollama"],
    )
    assert [(item.product_key, item.version) for item in versions] == [("ollama", "0.30.8")]

    # A version without a nearby product and without a single known entity is skipped.
    assert extract_versions("Version 1.2.3 notes", "Nothing relevant here", taxonomy, []) == ()
    # IP-like dotted strings are ignored.
    assert (
        extract_versions("Server 192.168.1.10 ping", "No version here", taxonomy, ["linux"]) == ()
    )


def test_taxonomy_validation_errors(tmp_path: Path, stopwords: frozenset[str]) -> None:
    invalid = tmp_path / "bad.yaml"
    invalid.write_text(
        "version: 1\ncontours: {ai: {label: AI}}\n"
        "topics:\n  - id: t1\n    label: T\n    contour: unknown\n    keywords: [x]\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="unknown contour"):
        load_taxonomy(invalid, stopwords)

    duplicate = tmp_path / "duplicate.yaml"
    duplicate.write_text(
        "version: 1\ncontours: {ai: {label: AI}}\n"
        "topics:\n  - {id: t1, label: T, contour: ai, keywords: [model]}\n"
        "  - {id: t1, label: T2, contour: ai, keywords: [gpu]}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="Duplicate taxonomy topic id"):
        load_taxonomy(duplicate, stopwords)

    no_tokens = tmp_path / "empty-term.yaml"
    no_tokens.write_text(
        "version: 1\ncontours: {ai: {label: AI}}\n"
        "topics:\n  - {id: t1, label: T, contour: ai, keywords: ['of the']}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="no searchable tokens"):
        load_taxonomy(no_tokens, stopwords)

    missing = tmp_path / "missing.yaml"
    with pytest.raises(ConfigError, match="Cannot load taxonomy"):
        load_taxonomy(missing, stopwords)
