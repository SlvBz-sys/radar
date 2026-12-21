from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from radar.core.errors import ConfigError
from radar.modules.processing import build
from radar.modules.processing.clustering import cluster_documents
from radar.modules.processing.config import ProcessingConfig, load_processing_config
from radar.modules.processing.models import StoredDocument
from radar.modules.processing.scoring import compute_topic_metrics
from radar.modules.processing.taxonomy import load_taxonomy
from radar.modules.processing.text import load_stopwords, sha256_hex, tokenize

MODULE_DIR = Path(__file__).resolve().parents[1] / "src" / "radar" / "modules" / "processing"
T0 = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def stopwords() -> frozenset[str]:
    return load_stopwords(MODULE_DIR / "stopwords.yaml")


@pytest.fixture(scope="module")
def taxonomy(stopwords: frozenset[str]):  # type: ignore[no-untyped-def]
    return load_taxonomy(MODULE_DIR / "taxonomy.yaml", stopwords)


def _doc(
    raw_id: int,
    *,
    source_id: str = "src",
    title: str,
    text: str,
    effective_at: datetime = T0,
    language: str = "en",
    uri: str | None = None,
    topics: dict[str, float] | None = None,
    entities: tuple[str, ...] = (),
) -> StoredDocument:
    title_tokens = tokenize(title, frozenset())
    body_tokens = tokenize(text, frozenset())
    return StoredDocument(
        raw_item_id=raw_id,
        source_id=source_id,
        processed_revision=1,
        effective_at=effective_at,
        published_at=effective_at,
        title_clean=title,
        clean_text=text,
        language=language,
        canonical_url=uri,
        url_hash=sha256_hex(uri) if uri else None,
        title_hash=sha256_hex(" ".join(title_tokens)),
        content_hash=sha256_hex(" ".join(title_tokens + body_tokens)),
        topics=topics or {},
        entities=entities,
    )


def test_processing_module_has_no_ai_imports() -> None:
    forbidden = {"openai", "fastembed", "torch", "transformers", "sentence_transformers"}
    for path in sorted(MODULE_DIR.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for name in forbidden:
            assert f"import {name}" not in text
            assert f"from {name}" not in text
    pyproject = (MODULE_DIR.parents[3] / "pyproject.toml").read_text(encoding="utf-8")
    for name in forbidden:
        assert name not in pyproject


def test_processing_config_defaults_and_validation() -> None:
    cfg = ProcessingConfig()
    assert cfg.interval_seconds == 900
    assert cfg.timezone == "Europe/Moscow"
    assert cfg.batch_size == 200
    assert cfg.story_window_hours == 72
    assert cfg.duplicate_threshold == 0.70
    assert cfg.story_threshold == 0.40
    assert cfg.max_text_chars == 20000
    assert cfg.trend_baseline_days == 7
    assert cfg.score_half_life_hours == 24.0
    assert cfg.status_note is True

    custom = load_processing_config(
        {
            "interval_seconds": 60,
            "timezone": "UTC",
            "batch_size": 10,
            "story_window_hours": 24,
            "duplicate_threshold": 0.8,
            "story_threshold": 0.3,
            "max_text_chars": 500,
            "trend_baseline_days": 3,
            "score_half_life_hours": 12,
            "status_note": False,
        }
    )
    assert custom.timezone == "UTC"
    assert custom.status_note is False

    for bad in (
        {"unknown": 1},
        {"interval_seconds": 59},
        {"timezone": "Mars/Phobos"},
        {"batch_size": 0},
        {"story_window_hours": 0},
        {"duplicate_threshold": 0.4},
        {"story_threshold": 0.9, "duplicate_threshold": 0.8},
        {"max_text_chars": 10},
        {"trend_baseline_days": 0},
        {"score_half_life_hours": 0.5},
    ):
        with pytest.raises(ConfigError, match="Invalid processing config"):
            load_processing_config(bad)
        with pytest.raises(ValidationError):
            ProcessingConfig.model_validate(bad)


def test_build_processing_module_contract() -> None:
    module = build({"interval_seconds": 300, "timezone": "UTC"})
    assert module.name == "processing"
    assert module.migrations_dir is not None and module.migrations_dir.is_dir()
    assert module.templates_dir is not None and module.templates_dir.is_dir()
    assert (module.templates_dir / "status.md.j2").is_file()
    assert len(module.handlers) == 1
    handler = module.handlers[0]
    assert handler.type == "processing.update"
    assert handler.concurrency_group == "cpu"
    assert handler.timeout_seconds == 600
    assert handler.payload_model.model_validate({}).model_dump() == {
        "mode": "incremental",
        "limit": None,
    }
    assert handler.payload_model.model_validate({"mode": "full"}).model_dump() == {
        "mode": "full",
        "limit": None,
    }
    with pytest.raises(ValidationError):
        handler.payload_model.model_validate({"mode": "other"})
    assert len(module.schedules) == 1
    schedule = module.schedules[0]
    assert schedule.id == "processing.update"
    assert schedule.job_type == "processing.update"
    assert schedule.kind == "interval"
    assert schedule.interval_seconds == 300
    assert schedule.timezone == "UTC"


def test_cluster_documents_exact_and_near_duplicates(stopwords: frozenset[str]) -> None:
    body = (
        "Proxmox VE 9.0 brings new LXC container features and ZFS improvements "
        "for homelab servers today."
    )
    docs = [
        _doc(
            1,
            source_id="a",
            title="Proxmox VE 9.0 released with new LXC features",
            text=body,
            effective_at=T0 - timedelta(hours=3),
            uri="https://example.com/proxmox-9",
        ),
        _doc(
            2,
            source_id="b",
            title="Proxmox VE 9.0 released with new LXC features",
            text=body,
            effective_at=T0 - timedelta(hours=2),
            uri="https://example.com/proxmox-9?utm_source=feed",
        ),
        _doc(
            3,
            source_id="c",
            title="Proxmox VE 9.0 launch adds new LXC container features",
            text=(
                "Proxmox VE 9.0 brings new LXC container features and ZFS improvements "
                "for homelab servers now."
            ),
            effective_at=T0 - timedelta(hours=1),
            uri="https://example.org/proxmox-launch",
        ),
        _doc(
            4,
            source_id="d",
            title="Kubernetes networking changes for cloud clusters",
            text="Kubernetes networking and ingress changes for cloud clusters.",
            effective_at=T0 - timedelta(minutes=30),
            uri="https://example.net/k8s",
        ),
    ]
    clusters = cluster_documents(
        docs,
        stopwords=stopwords,
        story_threshold=0.4,
        duplicate_threshold=0.7,
    )
    assert len(clusters) == 2
    assert clusters[0].id == 1
    assert [member.raw_item_id for member in clusters[0].members] == [1, 2, 3]
    assert clusters[0].members[0].is_duplicate is False
    assert clusters[0].members[1].is_duplicate is True
    assert clusters[0].members[1].similarity == 1.0
    # Joined via the TF-IDF centroid as a related story item; Jaccard stayed below 0.70.
    assert clusters[0].members[2].is_duplicate is False
    assert clusters[0].members[2].similarity >= 0.4
    assert clusters[1].id == 2
    assert [member.raw_item_id for member in clusters[1].members] == [4]

    # Reversing input order does not change the deterministic result.
    reordered = cluster_documents(
        list(reversed(docs)),
        stopwords=stopwords,
        story_threshold=0.4,
        duplicate_threshold=0.7,
    )
    assert [c.id for c in reordered] == [c.id for c in clusters]
    assert [[m.raw_item_id for m in c.members] for c in reordered] == [
        [m.raw_item_id for m in c.members] for c in clusters
    ]


def test_cluster_documents_threshold_and_language(stopwords: frozenset[str]) -> None:
    docs = [
        _doc(
            1,
            source_id="a",
            title="Linux kernel 7.4 released with filesystem fixes",
            text="Linux kernel 7.4 includes ext4 and btrfs fixes for servers.",
            effective_at=T0 - timedelta(hours=2),
            uri="https://example.com/linux",
        ),
        _doc(
            2,
            source_id="b",
            title="Ядро Linux 7.4: исправления файловой системы",
            text="Linux kernel 7.4 includes ext4 and btrfs fixes for servers today.",
            effective_at=T0 - timedelta(hours=1),
            language="ru",
            uri="https://example.org/linux-ru",
        ),
        _doc(
            3,
            source_id="c",
            title="Completely different topic about databases",
            text="SQLite vacuum and transactions for embedded databases.",
            effective_at=T0 - timedelta(minutes=30),
            uri="https://example.net/db",
        ),
    ]
    clusters = cluster_documents(
        docs,
        stopwords=stopwords,
        story_threshold=0.95,
        duplicate_threshold=1.0,
    )
    # Even with same text, different languages do not merge through Jaccard/centroid.
    assert len(clusters) == 3


def test_compute_topic_metrics_windows_baseline_and_zero_case(
    taxonomy,  # type: ignore[no-untyped-def]
) -> None:
    occurrences = [
        ("ai-models", T0 - timedelta(hours=2), "src-a"),
        ("ai-models", T0 - timedelta(hours=5), "src-b"),
        ("ai-models", T0 - timedelta(hours=10), "src-a"),
        ("ai-models", T0 - timedelta(hours=26), "src-c"),
        ("ai-models", T0 - timedelta(days=2, hours=1), "src-a"),
        ("ai-models", T0 - timedelta(days=2, hours=2), "src-b"),
        ("ai-models", T0 - timedelta(days=3, hours=1), "src-a"),
        ("proxmox-virtualization", T0 - timedelta(hours=1), "src-proxmox"),
    ]
    metrics = compute_topic_metrics(
        taxonomy,
        occurrences,
        now=T0,
        baseline_days=3,
    )
    by_id = {score.topic_id: score for score in metrics.scores}
    assert len(by_id) == len(taxonomy.topics)
    ai = by_id["ai-models"]
    assert ai.mentions_24h == 3
    assert ai.mentions_prev_24h == 1
    assert ai.distinct_sources_24h == 2
    assert ai.velocity == round(3 / 24, 4)
    assert ai.acceleration == 2.0
    assert ai.baseline_mean == round(4 / 3, 4)
    assert ai.zscore > 0
    assert ai.trend_score > 0
    proxmox = by_id["proxmox-virtualization"]
    assert proxmox.mentions_24h == 1
    assert proxmox.mentions_prev_24h == 0
    assert proxmox.trend_score > 0
    empty = by_id["windows-server"]
    assert empty.mentions_24h == 0
    assert empty.zscore == 0.0
    assert empty.trend_score == 0.0

    daily = {(row.topic_id, row.day): row for row in metrics.daily}
    assert daily[("ai-models", (T0 - timedelta(days=2)).date().isoformat())].mentions == 2
    assert daily[("ai-models", (T0 - timedelta(days=2)).date().isoformat())].distinct_sources == 2
    assert daily[("proxmox-virtualization", T0.date().isoformat())].mentions == 1
