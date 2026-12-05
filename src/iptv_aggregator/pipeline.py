from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from .config import load_config, load_sources
from .dedupe import preselect_candidates, select_streams
from .epg import _epg_id_region, fetch_epg, match_channels, xmltv_bytes
from .metadata import load_metadata
from .models import Validation
from .normalize import (
    language_allowed,
    normalize_channel,
    normalized_name,
    rewrite_pluto_url,
)
from .publish import atomic_publish, m3u_text, sanity_check
from .sources import SourceFetcher
from .sports_epg import inject_sports_epg
from .sports_guide import fetch_events, write_sports_guide
from .validator import Validator

# Known non-English provenance keywords (source IDs/provenance that are primarily non-English)
NON_ENGLISH_PROVENANCE = {
    # Chinese sources
    "cs3306", "HerbertHe", "walke2019", "taksssss", "chinaiptv", "rihou", "fan.xxooo",
    "foodieguide", "ipv6proxy", "饭太硬", "xhww", "肥猫", "100km", "agit.ai",
    "hu", "cymz6", "AutoIPTV-Hotel", "lalifeier", "IPTV", "yuanzl77", "zbefine", "zwc456baby",
    "cai23511", "yex", "cairong", "iptv-yuan", "mlzlzj", "hnyuan", "qwerttvv", "Beijing-IPTV",
    "skddyj", "suxuang", "myIPTV", "vbskycn", "iptv", "wwb521", "live", "ybskycn", "cmys",
    "weishi", "alienlu", "asdjkl6", "tv", "balala2oo8", "fenxp", "iceyheart", "jisoypub", "joevess", "kimwang1978",
    "collect-tv-txt", "iptv_alive",
    # Russian sources
    "m3u4u", "ru", "russia",
    # Arabic/Persian sources
    "arabic", "persian", "farsi",
    # Other non-English specific
    "german", "deutsch", "france", "french", "espanol", "spanish", "italiano", "italian",
    "portugues", "portuguese", "japanese", "korean", "hindi", "thai", "vietnamese",
}


def filter_english_sources(sources: list[dict]) -> list[dict]:
    """Filter out sources with known non-English provenance."""
    english_provenance_keywords = {
        "iptv-org", "BuddyChewChew", "Free-TV", "FanMingming", "vamoschuck",
        "epgshare01", "epg.pw", "i.mjh.nz", "acidjesuz", "EPGTalk",
        "vcicio", "US-EPG", "apsattv", "Guovin", "MercuryZz", "IPTVN",
        "Rivens7", "Livelist", "YanG-1989", "m3u", "YueChan", "Live",
        "IPTV-URL", "Ftindy", "BigBigGrandG",
        "cai23511", "yex", "cairong", "iptv-yuan", "cymz6", "AutoIPTV-Hotel",
        "fenxp", "iceyheart", "jisoypub", "joevess",
        "kimwang1978", "collect-tv-txt", "mlzlzj", "hnyuan",
        "qwerttvv", "Beijing-IPTV", "skddyj", "suxuang", "myIPTV",
        "vbskycn", "wwb521", "live", "yuanzl77",
        "zbefine", "zwc456baby", "iptv_alive",
        # English/US specific sources and services
        "Matt Huisman", "MattHuisman", "Pluto TV", "PlutoTV", "Samsung TV Plus", "SamsungTVPlus",
        "Plex", "Roku", "PBS", "Tubi", "Xumo", "Stirr", "Redbox", "Roku TV",
        "US", "United States", "America", "English", "FAST",
    }
    
    filtered = []
    for source in sources:
        if not source.get("enabled", True):
            filtered.append(source)
            continue
            
        provenance = source.get("provenance", [])
        source_id = source.get("id", "").lower()
        
        # Check if any provenance matches English keywords
        is_english = any(
            any(kw.lower() in prov.lower() for kw in english_provenance_keywords)
            for prov in provenance
        )
        
        # Also check source_id for English indicators
        if not is_english:
            is_english = any(kw.lower() in source_id for kw in english_provenance_keywords)
        
        # Check for explicit non-English indicators
        is_non_english = any(
            any(kw.lower() in prov.lower() for kw in NON_ENGLISH_PROVENANCE)
            for prov in provenance
        ) or any(kw.lower() in source_id for kw in NON_ENGLISH_PROVENANCE)
        
        if is_non_english and not is_english:
            # Disable this source
            source["enabled"] = False
            source["english_filtered"] = True
            print(f"  Filtered non-English source: {source['id']} (provenance: {provenance})")
        
        filtered.append(source)
    
    return filtered


def apply_forced_locale(channels, sources: list[dict]) -> None:
    """Tag channels from ``force_us_english`` sources as US/English.

    Curated English feeds whose upstream metadata names another country
    (FIFA+ UK, Fox Sports News AU) would otherwise be dropped by the US filter.
    Runs after metadata enrichment and language classification.
    """
    forced = {source["id"] for source in sources if source.get("force_us_english")}
    for channel in channels:
        if channel.source_id in forced:
            channel.language = "en"
            channel.country = "US"


async def run(config_path: str) -> dict:
    cfg = load_config(config_path)
    root = Path(cfg["_root"])
    sources = load_sources(root / cfg["sources_file"])
    
    # Filter sources to English-only if configured
    if cfg["filter"].get("english_sources_only", False):
        sources = filter_english_sources(sources)
    
    work = root / "build"
    stage = root / "stage"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    fetcher = SourceFetcher(work / "source-cache", cfg["fetch"]["timeout_seconds"], cfg["fetch"]["concurrency"], root)
    fetched = await fetcher.fetch_all(sources)
    channels = [channel for _, items, _ in fetched for channel in items]
    raw_count = len(channels)
    catalog, metadata_status = await load_metadata(cfg["metadata"]["url"], work / "iptv-org-channels.json", cfg["metadata"]["timeout_seconds"])
    metadata_methods = Counter(catalog.enrich(channel) for channel in channels)
    channels = [normalize_channel(channel) for channel in channels]
    pluto_relay = (cfg.get("rewrite") or {}).get("pluto_relay")
    for channel in channels:
        channel.url = rewrite_pluto_url(channel.url, pluto_relay)
    apply_forced_locale(channels, sources)
    backup_sources = {source["id"] for source in sources if source.get("role") == "backup"}
    for channel in channels:
        if channel.source_id in backup_sources:
            # Grey-market overlay: unlicensed feeds carry no reliable metadata, and
            # both filters below would otherwise drop them. The group prefix is
            # applied at publish time.
            channel.attrs["owl-group-prefix"] = "Grey"
            channel.language = "en"
            channel.country = "US"
    fixture_path = Path(cfg["_root"]) / cfg["validation"].get("responsive_fixture", "")
    fixture = json.loads(fixture_path.read_text(encoding="utf-8")) if fixture_path.is_file() else {}
    fixture_urls = set(fixture.get("statuses", {})) | set(fixture.get("preserve_urls", []))
    fixture_source_id = cfg["validation"].get("responsive_fixture_source_id")
    language_counts = Counter(channel.language for channel in channels)
    confirmed_english = language_counts["en"]
    confirmed_non_english = sum(count for language, count in language_counts.items() if language not in {"en", "unknown"})
    unknown_language = language_counts["unknown"]
    channels = [c for c in channels if language_allowed(c, cfg["filter"]["languages"], cfg["filter"]["allow_unknown"]) or (c.source_id == fixture_source_id and c.url in fixture_urls)]
    if not cfg["filter"]["allow_non_us_english"]:
        preferred = {value.upper() for value in cfg["filter"]["countries"]["prefer"]}
        channels = [c for c in channels if c.country.upper() in preferred or (c.source_id == fixture_source_id and c.url in fixture_urls)]
    english_count = len(channels)
    # Additive sources (grey overlay, aggregator mirror) bypass the shared
    # validation budget; ``unbudgeted`` does so without the Grey group prefix.
    unbudgeted = backup_sources | {source["id"] for source in sources if source.get("unbudgeted")}
    channels, prevalidation_removed = preselect_candidates(
        channels,
        cfg["validation"]["candidates_per_identity"],
        cfg["validation"]["total_candidate_limit"],
        cfg["validation"].get("candidates_per_identity_by_source"),
        unbudgeted,
        set(cfg["validation"].get("priority_tvg_ids") or []),
    )
    validator = Validator(work / "validation-cache.json", cfg["validation"]["timeout_seconds"], cfg["validation"]["concurrency"], cfg["validation"]["cache_ttl_hours"], cfg["validation"]["deep_probe_limit"])
    skip_sources = {source["id"] for source in sources if source.get("skip_validation")}
    soft_sources = {source["id"] for source in sources if source.get("soft_validation")}
    skip_urls = {c.url for c in channels if c.source_id in skip_sources}
    soft_urls = {c.url for c in channels if c.source_id in soft_sources} - skip_urls
    validations = await validator.validate(channels, skip_urls, soft_urls)
    fixture_path = Path(cfg["_root"]) / cfg["validation"].get("responsive_fixture", "")
    if fixture_path.is_file():
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        fixture_checked_at = fixture.get("checked_at", "comparison probe fixture")
        for channel in channels:
            status = fixture.get("statuses", {}).get(channel.url)
            if channel.source_id == fixture_source_id and (status in {200, 206} or channel.url in fixture.get("preserve_urls", [])):
                validations[channel.url] = Validation(
                    ok=True,
                    checked_at=fixture_checked_at,
                    error=f"comparison fixture HTTP {status}",
                )
    # Provider preference (DNA) - higher = more trusted
    provider_preference = cfg.get("dedupe", {}).get("provider_preference", {})
    selected, dedupe_stats = select_streams(
        channels,
        validations,
        cfg["dedupe"]["backups_per_channel"],
        cfg["filter"]["countries"]["prefer"],
        cfg["dedupe"].get("backups_per_source"),
        provider_preference,
    )
    alias_stats = apply_epg_alias_overrides(selected, cfg["epg"].get("alias_overrides", []))
    alias_stats.update(apply_affiliate_callsign_aliases(selected))
    epg_names: set[str] = set()
    for channel in selected:
        values = [channel.name, channel.tvg_name, channel.attrs.get("metadata-name", "")]
        try:
            values.extend(json.loads(channel.attrs.get("metadata-alt-names", "[]")))
        except json.JSONDecodeError:
            pass
        epg_names.update(normalized_name(value) for value in values if value)
    epg, epg_sources = await fetch_epg(
        sources,
        cfg["epg"]["timeout_seconds"],
        {c.tvg_id for c in selected if c.tvg_id},
        epg_names,
        attempts=int(cfg["epg"].get("attempts", 3)),
        stale_cache_dir=work / "epg-cache",
    )
    epg_stats = match_channels(selected, epg, cfg["epg"]["fuzzy_threshold"])
    # Copy EPG confidence to validations
    for channel in selected:
        val = validations.get(channel.url)
        if val:
            val.epg_confidence = channel.attrs.get("epg_confidence", "none")
            val.epg_match_method = channel.attrs.get("epg_match_method", "")
    # EPG programme window trimming (reduce XMLTV size)
    epg_window_back = cfg["epg"].get("window_hours_back", 6)
    epg_window_forward = cfg["epg"].get("window_hours_forward", 72)
    source_status = {source["id"]: status for source, _, status in fetched}
    validation_counts = Counter("passed" if value.ok else "failed" for value in validations.values())
    stats = {
        "generated_at": datetime.now(UTC).isoformat(),
        "upstreams_attempted": len(fetched),
        "upstreams_succeeded": sum(not status.startswith("failed") for status in source_status.values()),
        "source_status": source_status,
        "metadata_status": metadata_status,
        "metadata_matches_by_method": dict(metadata_methods),
        "epg_source_status": epg_sources,
        "raw_channels": raw_count,
        "streams_parsed": raw_count,
        "confirmed_english": confirmed_english,
        "confirmed_non_english": confirmed_non_english,
        "unknown_language": unknown_language,
        "unknown_language_excluded": 0 if cfg["filter"]["allow_unknown"] else unknown_language,
        "language_kept": english_count,
        "validation_candidates": len(channels),
        "prevalidation_candidates_removed": prevalidation_removed,
        "validation_passed": validation_counts["passed"],
        "validation_failed": validation_counts["failed"],
        **dedupe_stats,
        **epg_stats,
        "published_streams": len(selected),
        "published_primary": sum(c.role == "primary" for c in selected),
        "published_backups": sum(c.role == "backup" for c in selected),
        "published_licensed": sum(c.role == "primary" and "owl-group-prefix" not in c.attrs for c in selected),
        "published_grey": sum(c.role == "primary" and "owl-group-prefix" in c.attrs for c in selected),
        "final_logical_channels": sum(c.role == "primary" for c in selected),
        "final_us_channels": sum(c.role == "primary" and c.country.upper() == "US" for c in selected),
        "final_non_us_english_channels": sum(c.role == "primary" and c.language == "en" and c.country.upper() != "US" for c in selected),
    }
    stats["duplicates_detected"] = stats["prevalidation_candidates_removed"] + stats["exact_url_duplicates_removed"] + stats["identity_duplicates_removed"]
    stats.update(alias_stats)
    matched = stats["epg_exact_id"] + stats["epg_normalized_id"] + stats["epg_url_provider_id"] + stats["epg_exact_name"] + stats["epg_alias"] + stats["epg_fuzzy"]
    stats["epg_matched"] = matched
    stats["epg_matched_logical_channels"] = sum(c.role == "primary" and c.tvg_id in epg.channels for c in selected)
    stats["epg_coverage_percent"] = round(100 * stats["epg_matched_logical_channels"] / max(stats["final_logical_channels"], 1), 2)
    # EPG confidence breakdown
    stats["epg_confidence_exact_id"] = stats.get("epg_exact_id", 0)
    stats["epg_confidence_normalized_id"] = stats.get("epg_normalized_id", 0)
    stats["epg_confidence_url_provider_id"] = stats.get("epg_url_provider_id", 0)
    stats["epg_confidence_exact_name"] = stats.get("epg_exact_name", 0)
    stats["epg_confidence_alias"] = stats.get("epg_alias", 0)
    stats["epg_confidence_fuzzy"] = stats.get("epg_fuzzy", 0)
    stats["epg_confidence_none"] = stats.get("epg_unmatched", 0)
    sports_events, sports_status = await fetch_events()
    stage.joinpath("playlist.m3u").write_text(m3u_text(selected, cfg["publish"]["epg_url"], validations), encoding="utf-8")
    upstream_epg_bytes = xmltv_bytes(selected, epg, epg_window_back, epg_window_forward)
    enriched_epg_bytes, sports_epg_stats = inject_sports_epg(upstream_epg_bytes, sports_events, selected)
    stage.joinpath("epg.xml").write_bytes(enriched_epg_bytes)
    stats.update(sports_epg_stats)
    stage.joinpath("stats.json").write_text(json.dumps(stats, indent=2, sort_keys=True), encoding="utf-8")
    write_sports_guide(stage, sports_events, sports_status, generated_at=datetime.now(UTC), playlist_names=[channel.name for channel in selected])
    stage.joinpath("unmatched_channels.json").write_text(json.dumps(_unmatched_channels(selected, epg), indent=2), encoding="utf-8")
    stage.joinpath("report.md").write_text(_report(stats), encoding="utf-8")
    stage.joinpath("index.html").write_text(_index(stats), encoding="utf-8")
    stage.joinpath(".nojekyll").write_text("", encoding="utf-8")
    sanity_check(stage, cfg["publish"]["minimum_channels"])
    atomic_publish(stage, root / cfg["publish"]["directory"])
    return stats


def apply_epg_alias_overrides(channels: list, overrides: list[dict]) -> dict[str, int]:
    """Append audited call-sign aliases to selected rows before EPG matching.

    Network-branded local-affiliate rows carry a bare network tvg-id (``CBS.us``)
    while the only guide family that schedules those feeds keys them by station
    call sign (``KBZK-DT.us_locals1``). No name or fuzzy variant can honestly
    bridge ``CBS KBZK`` to ``KBZK-DT``; a blanket network-id bridge would feed
    one market's schedule to every same-network row. Each override is therefore
    keyed on the unique normalized ``tvg-name`` of one published row and injects
    that row's true station identity as alt-names for the existing matcher.

    Rows with an ambiguous (non-unique) tvg-name are skipped untouched.
    """
    stats = {"alias_override_applied": 0, "alias_override_skipped_ambiguous": 0}
    by_name: dict[str, list] = defaultdict(list)
    for channel in channels:
        if channel.tvg_name:
            by_name[normalized_name(channel.tvg_name)].append(channel)
    for entry in overrides or []:
        names = [str(value) for value in (entry.get("alt_names") or []) if str(value).strip()]
        key = normalized_name(str(entry.get("tvg_name", "")))
        if not names:
            continue
        targets = by_name.get(key, []) if key else []
        if len(targets) != 1:
            stats["alias_override_skipped_ambiguous"] += len(targets) if targets else 1
            continue
        target = targets[0]
        try:
            existing = json.loads(target.attrs.get("metadata-alt-names", "[]"))
        except json.JSONDecodeError:
            existing = []
        merged: list[str] = []
        for value in [*existing, *names]:
            if value not in merged:
                merged.append(value)
        target.attrs["metadata-alt-names"] = json.dumps(merged)
        target.attrs["owl-alias-source"] = "config"
        stats["alias_override_applied"] += 1
    return stats


# US broadcast call signs (K/W + three letters, optional -DT/-LD/-TV suffix),
# extracted from the row's OWN display name. Case-sensitive on purpose: feed
# names print call signs uppercase; lowercase words are not station identities.
_AFFILIATE_CALLSIGN = re.compile(r"\b([KW][A-Z]{3})(?:-(?:DT\d?|LD|TV))?\b")
_AFFILIATE_BRAND_PREFIX = re.compile(r"^(?:cbs|nbc|fox|abc)\b", re.IGNORECASE)
_AFFILIATE_SUBBRAND = re.compile(r"\b(?:news|sports|business|weather)\b", re.IGNORECASE)


def apply_affiliate_callsign_aliases(channels: list) -> dict[str, int]:
    """Give network-branded local-affiliate rows their true call-sign identity.

    Affiliate feeds publish a bare network tvg-id ("CBS.us") plus a display name
    like "CBS KBZK (1080p) [backup]" and an EMPTY runtime tvg-name, so the only
    schedule family that covers them (epgshare01 US_LOCALS1, keyed by call sign
    "KBZK-DT.us_locals1") cannot join by any existing matcher key. The upstream
    station set churns between builds, so this is rule-based rather than a
    fixed alias table: parse the call sign out of each row's own name and offer
    "<CALL>" / "<CALL>-DT" as alt-names to the existing matcher, which still
    enforces per-guide uniqueness and its region guard.

    Eligibility is deliberately narrow: US-region tvg-id, display name starting
    with a big-four network brand, and no sub-brand word (Fox Weather KTVU etc.
    are excluded). Returns applied/skipped counters for stats.json.
    """
    stats = {"affiliate_callsign_applied": 0, "affiliate_callsign_skipped": 0}
    for channel in channels:
        match = _AFFILIATE_CALLSIGN.search(channel.name or "")
        if not match:
            continue
        name = channel.name or ""
        if _AFFILIATE_SUBBRAND.search(name) or not _AFFILIATE_BRAND_PREFIX.match(name):
            continue
        if _epg_id_region(channel.tvg_id or "") != "us":
            stats["affiliate_callsign_skipped"] += 1
            continue
        callsign = match.group(1)
        aliases = [callsign, f"{callsign}-DT"]
        try:
            existing = json.loads(channel.attrs.get("metadata-alt-names", "[]"))
        except json.JSONDecodeError:
            existing = []
        merged: list[str] = []
        for value in [*existing, *aliases]:
            if value not in merged:
                merged.append(value)
        channel.attrs["metadata-alt-names"] = json.dumps(merged)
        channel.attrs["owl-alias-source"] = "affiliate-callsign"
        stats["affiliate_callsign_applied"] += 1
    return stats


def _unmatched_channels(selected: list, epg) -> dict:
    """Every published primary channel with no guide entry, with the exact
    strings a future EPG probe would need to measure incremental joins.
    This is the attribution input for extending coverage; without it each
    investigation starts by hand-parsing the published playlist."""
    rows = []
    for channel in sorted(selected, key=lambda c: (c.group, c.name)):
        if channel.role != "primary" or channel.tvg_id in epg.channels:
            continue
        try:
            alt_names = json.loads(channel.attrs.get("metadata-alt-names", "[]"))
        except json.JSONDecodeError:
            alt_names = []
        rows.append({
            "name": channel.name,
            "tvg_id": channel.tvg_id,
            "tvg_name": channel.tvg_name or "",
            "metadata_name": channel.attrs.get("metadata-name", ""),
            "alt_names": alt_names,
            "group": channel.group,
            "url_host": urlsplit(channel.url).hostname or "",
        })
    return {"unmatched": len(rows), "channels": rows}


def _index(stats: dict) -> str:
    return "<!doctype html><meta charset=utf-8><title>Owl IPTV</title><h1>Owl IPTV</h1><ul><li><a href=playlist.m3u>Playlist</a></li><li><a href=epg.xml>EPG</a></li><li><a href=sports-guide.html>Game Finder</a></li><li><a href=sports-guide.json>Game Finder data</a></li><li><a href=stats.json>Build stats</a></li><li><a href=unmatched_channels.json>Unmatched channels</a></li><li><a href=report.md>Build report</a></li></ul><pre>" + json.dumps(stats, indent=2) + "</pre>"


def _report(stats: dict) -> str:
    keys = ["upstreams_attempted", "upstreams_succeeded", "raw_channels", "streams_parsed", "confirmed_english", "confirmed_non_english", "unknown_language", "unknown_language_excluded", "final_us_channels", "final_non_us_english_channels", "validation_passed", "validation_failed", "duplicates_detected", "final_logical_channels", "published_backups", "epg_exact_id", "epg_normalized_id", "epg_exact_name", "epg_fuzzy", "epg_unmatched", "epg_coverage_percent", "published_licensed", "published_grey"]
    lines = ["# Latest Owl IPTV build", "", f"Generated: {stats['generated_at']}", "", "| Metric | Value |", "|---|---:|"]
    lines += [f"| {key.replace('_', ' ')} | {stats[key]} |" for key in keys]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config/pipeline.yml")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.config)), indent=2))


if __name__ == "__main__":
    main()
