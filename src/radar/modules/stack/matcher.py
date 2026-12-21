"""Deterministic matching of stack inventory against recent raw items and EOL data."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from .catalog import Catalog, CatalogEntry
from .config import StackConfig
from .models import EolAlert, RawCandidate, StackAlert, StackItem
from .text import (
    VERSION_RE,
    compare_versions,
    contains_phrases,
    ngram_sets,
    phrase_tokens,
    strip_html,
    tokenize,
)

SEVERITY_RANK = {"act": 0, "plan": 1, "info": 2}

PATCH_TERMS = tuple(
    phrase_tokens(term)
    for term in (
        "security",
        "vulnerability",
        "vulnerabilities",
        "cve",
        "advisory",
        "security update",
        "security updates",
        "security notice",
        "patch",
        "patches",
        "usn",
        "dsa",
        "rlsa",
        "fixed in",
        "openssl vulnerability",
    )
)
REGRESSION_TERMS = tuple(
    phrase_tokens(term)
    for term in (
        "regression",
        "regressions",
        "broken",
        "crash",
        "crashes",
        "panic",
        "panics",
        "bug",
        "bugs",
        "fails",
        "failing",
        "failure",
        "failures",
        "not working",
        "workaround",
        "known issue",
        "known issues",
        "incompatible",
    )
)
DEPRECATION_TERMS = tuple(
    phrase_tokens(term)
    for term in (
        "deprecation",
        "deprecated",
        "deprecate",
        "deprecates",
        "breaking",
        "breaking change",
        "breaking changes",
        "removed",
        "removal",
        "dropped",
        "no longer supported",
        "sunset",
    )
)
EOL_TERMS = tuple(
    phrase_tokens(term)
    for term in (
        "eol",
        "end of life",
        "end-of-life",
        "end of support",
        "support ends",
        "ends support",
    )
)
RELEASE_SIGNAL_TERMS = tuple(
    phrase_tokens(term)
    for term in (
        "release",
        "released",
        "releases",
        "release notes",
        "available",
        "now available",
        "new version",
        "launch",
        "launched",
        "introducing",
        "general availability",
        "ga",
    )
)
RELEASE_TERMS = RELEASE_SIGNAL_TERMS + tuple(
    phrase_tokens(term)
    for term in (
        "version",
        "upgrade",
        "update",
        "updated",
        "updates",
    )
)
PRICING_TERMS = tuple(
    phrase_tokens(term)
    for term in (
        "pricing",
        "price",
        "prices",
        "price change",
        "price changes",
        "price cut",
        "price cuts",
        "price drop",
        "price drops",
        "token pricing",
        "api pricing",
        "per million tokens",
        "billing",
        "rate limit",
        "rate limits",
        "usage limits",
        "cost",
        "costs",
    )
)


@dataclass(frozen=True, slots=True)
class _ItemMatcher:
    item: StackItem
    entry: CatalogEntry | None
    phrases: tuple[tuple[str, ...], ...]
    source_ids: frozenset[str]
    eol_product: str | None


def build_matchers(inventory: list[StackItem], catalog: Catalog) -> list[_ItemMatcher]:
    matchers: list[_ItemMatcher] = []
    for item in inventory:
        entry = catalog.resolve(item.name, item.aliases)
        raw_phrases: list[str] = [item.name, *item.aliases]
        if entry is not None:
            raw_phrases.extend([entry.name, *entry.aliases])
        compiled: list[tuple[str, ...]] = []
        seen: set[tuple[str, ...]] = set()
        for phrase in raw_phrases:
            tokens = phrase_tokens(phrase)
            if tokens and tokens not in seen:
                seen.add(tokens)
                compiled.append(tokens)
        source_ids = frozenset(entry.source_ids) if entry is not None else frozenset()
        eol_product = item.eol_product or (entry.eol_product if entry is not None else None)
        matchers.append(
            _ItemMatcher(
                item=item,
                entry=entry,
                phrases=tuple(compiled),
                source_ids=source_ids,
                eol_product=eol_product,
            )
        )
    return matchers


def _extract_candidate_version(candidate: RawCandidate) -> str | None:
    title_matches = VERSION_RE.findall(strip_html(candidate.title))
    if title_matches:
        return str(title_matches[0])
    summary_matches = VERSION_RE.findall(strip_html(candidate.summary))
    if summary_matches:
        return str(summary_matches[0])
    return None


def _title(candidate: RawCandidate) -> str:
    title = candidate.title.strip()
    if title:
        return title[:300]
    summary = strip_html(candidate.summary).strip()
    if summary:
        return summary[:120]
    return f"Запись #{candidate.id}"


def _matches_candidate(
    matcher: _ItemMatcher,
    candidate: RawCandidate,
    tokens: tuple[str, ...],
    ngrams: dict[int, set[tuple[str, ...]]],
) -> bool:
    if candidate.source_id in matcher.source_ids:
        return True
    return contains_phrases(tokens, matcher.phrases, ngrams)


def _classify_candidate(
    matcher: _ItemMatcher,
    candidate: RawCandidate,
    *,
    tokens: tuple[str, ...],
    ngrams: dict[int, set[tuple[str, ...]]],
    title_tokens: tuple[str, ...],
    title_ngrams: dict[int, set[tuple[str, ...]]],
    candidate_version: str | None,
    now: datetime,
) -> StackAlert | None:
    del tokens, ngrams, now
    item = matcher.item
    title = _title(candidate)
    source_hint = candidate.source_id in matcher.source_ids
    product_in_title = source_hint or contains_phrases(title_tokens, matcher.phrases, title_ngrams)
    patch_in_title = contains_phrases(title_tokens, PATCH_TERMS, title_ngrams)
    is_patch = "patches" in candidate.tags or (patch_in_title and product_in_title)
    kind: str | None = None
    severity = "plan"
    reason = ""
    if is_patch:
        kind = "patch"
        severity = "act"
        reason = "обновление безопасности / патч"
    elif "eol" in item.track and contains_phrases(title_tokens, EOL_TERMS, title_ngrams):
        kind = "eol"
        severity = "act"
        reason = "сообщение об окончании поддержки (EOL)"
    elif "regressions" in item.track and contains_phrases(
        title_tokens, REGRESSION_TERMS, title_ngrams
    ):
        kind = "regression"
        severity = "act"
        reason = "возможная регрессия или известная проблема"
    elif ("deprecations" in item.track or "breaking" in item.track) and contains_phrases(
        title_tokens, DEPRECATION_TERMS, title_ngrams
    ):
        kind = "deprecation"
        severity = "act"
        reason = "ломающее изменение или deprecation"
    elif "pricing" in item.track and contains_phrases(title_tokens, PRICING_TERMS, title_ngrams):
        kind = "release"
        severity = "plan"
        reason = "изменение цен или лимитов API"
    elif "releases" in item.track:
        release_signal = candidate.adapter == "github_releases" or contains_phrases(
            title_tokens, RELEASE_SIGNAL_TERMS, title_ngrams
        )
        if not release_signal:
            return None
        if candidate_version and item.version:
            comparison = compare_versions(candidate_version, item.version)
            if comparison is None:
                kind = "release"
                severity = "plan"
                reason = f"упоминается версия {candidate_version} (установлена {item.version})"
            elif comparison <= 0:
                return None
            else:
                kind = "release"
                severity = "plan"
                reason = f"доступна версия {candidate_version} (установлена {item.version})"
        elif candidate_version:
            kind = "release"
            severity = "plan"
            reason = f"новый релиз {candidate_version}"
        else:
            kind = "release"
            severity = "plan"
            reason = "новый релиз или обновление"
    if kind is None:
        return None
    return StackAlert(
        item_key=item.item_key,
        contour=item.contour,
        kind=kind,
        severity=severity,
        title=title,
        url=candidate.url,
        reason=reason,
        installed_version=item.version,
        candidate_version=candidate_version,
        raw_item_id=candidate.id,
        published_at=candidate.effective_at,
    )


def build_stack_alerts(
    raw_items: list[RawCandidate],
    inventory: list[StackItem],
    *,
    catalog: Catalog,
    eol_alerts: list[EolAlert],
    config: StackConfig,
    now: datetime,
) -> list[StackAlert]:
    matchers = build_matchers(inventory, catalog)
    if not matchers:
        return []
    all_terms = (
        PATCH_TERMS
        + REGRESSION_TERMS
        + DEPRECATION_TERMS
        + EOL_TERMS
        + RELEASE_TERMS
        + PRICING_TERMS
    )
    max_phrase_len = max(
        max(
            (len(tokens) for matcher in matchers for tokens in matcher.phrases),
            default=1,
        ),
        max((len(tokens) for tokens in all_terms), default=1),
    )

    collected: list[StackAlert] = []
    for candidate in raw_items:
        tokens = tokenize(f"{candidate.title}\n{candidate.summary}")
        ngrams = ngram_sets(tokens, max_phrase_len)
        title_tokens = tokenize(candidate.title)
        title_ngrams = ngram_sets(title_tokens, max_phrase_len)
        candidate_version = _extract_candidate_version(candidate)
        for matcher in matchers:
            if not _matches_candidate(matcher, candidate, tokens, ngrams):
                continue
            alert = _classify_candidate(
                matcher,
                candidate,
                tokens=tokens,
                ngrams=ngrams,
                title_tokens=title_tokens,
                title_ngrams=title_ngrams,
                candidate_version=candidate_version,
                now=now,
            )
            if alert is not None:
                collected.append(alert)

    by_key = {item.item_key: item for item in inventory}
    for eol_alert in eol_alerts:
        item = by_key.get(eol_alert.item_key)
        if item is None:
            continue
        collected.append(
            StackAlert(
                item_key=item.item_key,
                contour=item.contour,
                kind=eol_alert.kind,
                severity=eol_alert.severity,
                title=eol_alert.title,
                url=eol_alert.url,
                reason=eol_alert.reason,
                installed_version=eol_alert.installed_version,
                candidate_version=eol_alert.candidate_version,
                raw_item_id=None,
                published_at=now,
            )
        )

    def sort_key(alert: StackAlert) -> tuple[int, float, str, str, str, int]:
        published = alert.published_at.timestamp() if alert.published_at is not None else 0.0
        return (
            SEVERITY_RANK.get(alert.severity, 3),
            -published,
            alert.item_key,
            alert.kind,
            alert.title,
            alert.raw_item_id or 0,
        )

    collected.sort(key=sort_key)
    seen: set[tuple[object, ...]] = set()
    capped: Counter[str] = Counter()
    result: list[StackAlert] = []
    for alert in collected:
        if alert.candidate_version and alert.kind in ("release", "eol"):
            dedupe_key: tuple[object, ...] = (
                alert.item_key,
                alert.kind,
                alert.candidate_version.casefold(),
            )
        elif alert.raw_item_id is not None:
            dedupe_key = (alert.item_key, alert.kind, alert.raw_item_id)
        else:
            dedupe_key = (alert.item_key, alert.kind, alert.title.casefold())
        if dedupe_key in seen:
            continue
        if capped[alert.item_key] >= config.max_alerts_per_item:
            continue
        seen.add(dedupe_key)
        capped[alert.item_key] += 1
        result.append(alert)
    return result
