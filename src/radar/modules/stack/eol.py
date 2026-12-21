"""Optional endoflife.date client for EOL and latest-release alerts."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from radar.core.contracts import HttpClient

from .catalog import Catalog
from .config import StackConfig
from .models import EolAlert, StackItem
from .text import compare_versions, parse_iso_date


@dataclass(frozen=True, slots=True)
class EolFetchResult:
    alerts: tuple[EolAlert, ...]
    errors: tuple[str, ...]


def _cycles_list(payload: object) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        raise ValueError("expected a JSON list of release cycles")
    cycles: list[dict[str, Any]] = []
    for item in payload:
        if isinstance(item, dict):
            cycles.append(item)
    return cycles


def _match_cycle(cycles: list[dict[str, Any]], installed: str) -> dict[str, Any] | None:
    normalized = installed.strip().lstrip("vV")
    if not normalized:
        return None
    by_cycle = {str(cycle.get("cycle", "")).strip().lstrip("vV"): cycle for cycle in cycles}
    if normalized in by_cycle:
        return by_cycle[normalized]
    candidates = [
        (len(cycle), cycle_value)
        for cycle_value, cycle in by_cycle.items()
        if cycle_value
        and (normalized.startswith(cycle_value + ".") or cycle_value.startswith(normalized + "."))
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return by_cycle[candidates[0][1]]


def _latest_cycle(cycles: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not cycles:
        return None

    def sort_key(cycle: dict[str, Any]) -> tuple[str, str]:
        return (
            str(cycle.get("releaseDate") or cycle.get("latestReleaseDate") or ""),
            str(cycle.get("cycle") or ""),
        )

    return max(cycles, key=sort_key)


def _eol_state(cycle: dict[str, Any], today: date, warning_days: int) -> tuple[str, str] | None:
    raw = cycle.get("eol")
    if raw is True:
        return "act", "цикл больше не поддерживается (EOL)"
    eol_date = parse_iso_date(raw)
    if eol_date is None:
        return None
    if eol_date < today:
        return "act", f"поддержка завершена {eol_date.isoformat()} (EOL)"
    remaining = (eol_date - today).days
    if remaining <= warning_days:
        return "plan", f"поддержка завершится {eol_date.isoformat()} (через {remaining} дн.)"
    return None


def _alerts_for_item(
    item: StackItem,
    cycles: list[dict[str, Any]],
    *,
    slug: str,
    now: datetime,
    config: StackConfig,
) -> list[EolAlert]:
    if item.version is None:
        return []
    matched = _match_cycle(cycles, item.version)
    if matched is None:
        return []
    cycle_name = str(matched.get("cycle", item.version))
    page_url = f"{config.eol_page_base}/{slug}"
    alerts: list[EolAlert] = []

    eol = _eol_state(matched, now.date(), config.eol_warning_days)
    if eol is not None:
        severity, detail = eol
        alerts.append(
            EolAlert(
                item_key=item.item_key,
                kind="eol",
                severity=severity,
                title=f"{item.name} {cycle_name}: окончание поддержки",
                url=page_url,
                reason=f"установлена версия {item.version}; {detail}",
                installed_version=item.version,
                candidate_version=None,
            )
        )

    latest = _latest_cycle(cycles)
    if latest is not None:
        latest_cycle = str(latest.get("cycle", "")).strip()
        latest_version = str(latest.get("latest") or latest_cycle).strip()
        if latest_cycle and latest_cycle != cycle_name:
            alerts.append(
                EolAlert(
                    item_key=item.item_key,
                    kind="release",
                    severity="plan",
                    title=f"Доступна новая ветка {item.name} {latest_cycle}",
                    url=page_url,
                    reason=(
                        f"установлена {item.version} (цикл {cycle_name}), "
                        f"актуальный цикл {latest_cycle} ({latest_version})"
                    ),
                    installed_version=item.version,
                    candidate_version=latest_version or latest_cycle,
                )
            )
        elif latest_version:
            comparison = compare_versions(latest_version, item.version)
            if comparison is not None and comparison > 0:
                alerts.append(
                    EolAlert(
                        item_key=item.item_key,
                        kind="release",
                        severity="plan",
                        title=f"Доступно обновление {item.name} {latest_version}",
                        url=page_url,
                        reason=f"установлена {item.version}, доступна {latest_version}",
                        installed_version=item.version,
                        candidate_version=latest_version,
                    )
                )
    return alerts


async def fetch_eol_alerts(
    http: HttpClient,
    items: list[StackItem],
    catalog: Catalog,
    config: StackConfig,
    *,
    now: datetime,
) -> EolFetchResult:
    if not config.eol_enabled:
        return EolFetchResult(alerts=(), errors=())

    by_slug: dict[str, list[StackItem]] = {}
    for item in items:
        if "eol" not in item.track or item.version is None:
            continue
        entry = catalog.by_key.get(item.eol_product or "") if item.eol_product else None
        if entry is None:
            entry = catalog.resolve(item.name, item.aliases)
        product = item.eol_product or (entry.eol_product if entry is not None else None)
        if not product:
            continue
        by_slug.setdefault(product, []).append(item)

    alerts: list[EolAlert] = []
    errors: list[str] = []
    for slug in sorted(by_slug):
        url = f"{config.eol_api_base}/{slug}.json"
        try:
            response = await http.get(url)
        except Exception as exc:
            errors.append(f"endoflife.date {slug}: {exc}")
            continue
        if response.status != 200:
            errors.append(f"endoflife.date {slug}: HTTP {response.status}")
            continue
        try:
            decoded: object = json.loads(response.content.decode("utf-8"))
            cycles = _cycles_list(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            errors.append(f"endoflife.date {slug}: invalid response ({exc})")
            continue
        for item in by_slug[slug]:
            alerts.extend(_alerts_for_item(item, cycles, slug=slug, now=now, config=config))
    return EolFetchResult(alerts=tuple(alerts), errors=tuple(errors))
