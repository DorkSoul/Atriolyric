"""Mix cohesion: automatic genre/tag mixes and specified mixes that hold
together instead of mixing fast and slow, hard and relaxed songs of one broad
genre.

Labels alone pick the pool; this module reshapes it before the artist-balanced
sampler draws (app.discovery.sampling), in two independent steps:

1. Audio (needs vectors, app.audio_similarity). A few anchors - one drawn
   taste-weighted from the analysed tracks, then up to two more by other
   artists that sound near it and are about as energetic - define the mix's
   centre. Analysed candidates farther than MAX_DISTANCE from every anchor, or
   more than ENERGY_BAND (robust z, audio_similarity.energy) from the
   anchors' mean energy, are dropped. When that leaves too few tracks or
   artists to fill the mix, both limits widen by WIDEN_FACTOR and it is tried
   again, up to MAX_WIDENINGS times, after which there is no hard filter.
   Kept tracks are weighted up to AUDIO_FACTOR_RANGE by closeness and by a
   Gaussian of the energy gap. Unanalysed tracks are never dropped and get the
   median of those factors, so analysis coverage neither favours nor punishes
   them. Skipped (mode "labels") when audio is missing, too thin in this pool
   (COHESION_MIN_ANALYSED tracks and COHESION_MIN_COVERAGE of it) or the pool
   is under twice the mix size, where filtering can only hurt.
2. Labels (works with no audio at all). Tracks of one genre still differ in
   their more specific labels (Rock with Post-rock against Rock with Punk).
   Each candidate's labels, minus the mix's own, are compared with the union
   of the anchors' labels by IDF-weighted Jaccard overlap (rarer labels count
   more) and the weight is multiplied by LABEL_FACTOR_RANGE. Mood-like tags
   count here: they are good evidence even though they are never mixes of
   their own. A track with no other labels is left at 1.

Anchors are not forced into the mix. Ordering stays with _finish_mix."""

from __future__ import annotations

import logging
import math
import random
import statistics
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.discovery import audio
from app.discovery.common import MIX_MAX_PER_ARTIST
from app.discovery.sampling import _balanced_track_sample, _group_key, _Pick, _rng
from app.library_query import label_track_rows
from app.metadata_taxonomy import normalise_name
from app.models import MediaItem

logger = logging.getLogger("app.discovery")

# An analysed candidate farther than this (audio distance, the scale in
# app.discovery.audio) from every anchor is dropped; 1-2.5 is "related".
MAX_DISTANCE = 3.0
# ...or this far from the anchors' mean energy (robust z).
ENERGY_BAND = 0.75
# Both limits grow by this much per widening, at most MAX_WIDENINGS times.
WIDEN_FACTOR = 1.35
MAX_WIDENINGS = 4
# Extra anchors must be this near the first (and ANCHOR_ENERGY_BAND of its
# energy), and by another artist.
ANCHOR_NEAR_DISTANCE = 2.0
ANCHOR_ENERGY_BAND = 0.5
MAX_ANCHORS = 3
# Audio weight factor: linear from the first at distance 0 to the second at
# the distance limit in effect.
AUDIO_FACTOR_RANGE = (1.6, 0.5)
# Width of the energy Gaussian (scaled with a widened band), never below the floor.
ENERGY_SIGMA = 0.5
ENERGY_SIGMA_FLOOR = 0.35
# Audio is used only when this many pool tracks and this share of them are analysed.
COHESION_MIN_ANALYSED = 8
COHESION_MIN_COVERAGE = 0.3
# Label factor: 0.7 for no overlap with the anchors' labels, 1.3 for all.
LABEL_FACTOR_RANGE = (0.7, 1.3)
# Smoothing so a label found everywhere still counts a little.
LABEL_IDF_EPSILON = 0.05
# Labels are read for at most this many pool tracks (a taste-weighted random
# subset plus the anchors); the rest keep factor 1. A big genre can hold tens
# of thousands of tracks and the labels come from one query per batch.
LABEL_MAX_TRACKS = 6000
_ID_BATCH = 900


@dataclass
class CohesionInfo:
    """What was decided for one mix, kept so the shortfall pool of a genre
    mix is judged against the same anchors and limits, and for the log."""

    mode: str = "labels"
    anchors: list[int] = field(default_factory=list)
    anchor_energy: float = 0.0
    max_distance: float = MAX_DISTANCE
    energy_band: float = ENERGY_BAND
    # False when widening ran out and the audio filter was dropped.
    filtered: bool = True
    anchor_labels: frozenset[str] = frozenset()
    pool_before: int = 0
    pool_after: int = 0


def _enough(kept: Sequence[_Pick], limit: int) -> bool:
    artists = {_group_key(item) for item in kept}
    return len(kept) >= max(limit * 2, limit + 10) and len(artists) >= limit // MIX_MAX_PER_ARTIST + 2


def _audio_usable(pool: Sequence[_Pick], energy_of: Mapping[int, float], limit: int) -> bool:
    analysed = sum(1 for item in pool if item.id in energy_of)
    return (
        analysed >= COHESION_MIN_ANALYSED
        and analysed >= COHESION_MIN_COVERAGE * len(pool)
        and len(pool) >= limit * 2
    )


def _select_audio(
    db: Session,
    info: CohesionInfo,
    pool: Sequence[_Pick],
    weights: Mapping[int, float],
    energy_of: Mapping[int, float],
    limit: int,
    focus: Collection[int] | None = None,
    protected: Collection[int] = (),
) -> tuple[list[_Pick], dict[int, float]]:
    """Filter and weight `pool` against the anchors, widening info's limits
    (in place) from where they stand until `limit` can be filled. Returns the
    kept tracks and their audio-factor weights (unanalysed ones at the median
    factor). `focus` ids, when given, are what must be enough (a specified
    mix's best-matching tier); `protected` ids are never dropped (a specified
    mix's full matches when there are too few of them to choose among)."""
    analysed_ids = [item.id for item in pool if item.id in energy_of]
    distance_of = audio.distances_to(db, info.anchors, analysed_ids)
    distance_of.update({anchor: 0.0 for anchor in info.anchors if anchor in energy_of})
    gap_of = {i: abs(energy_of[i] - info.anchor_energy) for i in distance_of}

    def kept_at(max_distance: float, band: float) -> list[_Pick]:
        return [
            item
            for item in pool
            if item.id not in energy_of
            or item.id in protected
            or (
                item.id in distance_of
                and distance_of[item.id] <= max_distance
                and gap_of[item.id] <= band
            )
        ]

    kept = kept_at(info.max_distance, info.energy_band)
    for _ in range(MAX_WIDENINGS):
        counted = [item for item in kept if focus is None or item.id in focus]
        if _enough(counted, limit):
            break
        info.max_distance *= WIDEN_FACTOR
        info.energy_band *= WIDEN_FACTOR
        kept = kept_at(info.max_distance, info.energy_band)
    else:
        counted = [item for item in kept if focus is None or item.id in focus]
        if not _enough(counted, limit):
            info.filtered = False
            kept = list(pool)
    sigma = max(ENERGY_SIGMA_FLOOR, ENERGY_SIGMA * info.energy_band / ENERGY_BAND)
    near, far = AUDIO_FACTOR_RANGE
    factors: dict[int, float] = {}
    for item in kept:
        if item.id in distance_of:
            closeness = min(distance_of[item.id] / info.max_distance, 1.0)
            factors[item.id] = (near + (far - near) * closeness) * math.exp(
                -0.5 * (gap_of[item.id] / sigma) ** 2
            )
    typical = statistics.median(factors.values()) if factors else 1.0
    return kept, {item.id: factors.get(item.id, typical) for item in kept}


def _load_labels(
    db: Session, accessible: Collection[int], ids: Sequence[int], skip: Collection[str]
) -> dict[int, frozenset[str]]:
    """{media id: normalised genre and tag names minus `skip`} for the tracks
    that have any, in batches under SQLite's parameter limit."""
    found: dict[int, set[str]] = {}
    for start in range(0, len(ids), _ID_BATCH):
        batch = ids[start : start + _ID_BATCH]
        for _kind, name, media_id in db.execute(label_track_rows(accessible, MediaItem.id.in_(batch))):
            normalised = normalise_name(name)
            if normalised and normalised not in skip:
                found.setdefault(media_id, set()).add(normalised)
    return {media_id: frozenset(names) for media_id, names in found.items()}


def _label_factors(
    db: Session,
    accessible: Collection[int],
    pool: Sequence[_Pick],
    anchors: Sequence[int],
    anchor_labels: frozenset[str] | None,
    weights: Mapping[int, float],
    primary: Collection[str],
    rng: random.Random,
) -> tuple[dict[int, float], frozenset[str]]:
    """({media id: factor}, the anchors' label profile) for the tracks whose
    labels were read. With `anchor_labels` given (the shortfall pool of a
    genre mix) the profile is reused rather than read from the anchors."""
    skip = {normalise_name(name) for name in primary}
    ids = [item.id for item in pool]
    if len(ids) > LABEL_MAX_TRACKS:
        # Heavier (liked, familiar) tracks are likelier to be read; the same
        # rng makes the subset reproducible. The rest keep factor 1.
        keyed = sorted(
            ids, key=lambda i: rng.random() ** (1.0 / max(weights.get(i, 1.0), 1e-6)), reverse=True
        )
        ids = sorted(set(keyed[:LABEL_MAX_TRACKS]))
    wanted = ids if anchor_labels is not None else sorted({*ids, *anchors})
    labels = _load_labels(db, accessible, wanted, skip)
    if anchor_labels is None:
        anchor_labels = frozenset().union(*(labels.get(a, frozenset()) for a in anchors))
    if not anchor_labels:
        return {}, anchor_labels
    pool_ids = set(ids)
    document_frequency = Counter(name for i, names in labels.items() if i in pool_ids for name in names)
    total = len(pool_ids)

    def idf(name: str) -> float:
        return math.log((total + 1) / (document_frequency.get(name, 0) + 1)) + LABEL_IDF_EPSILON

    low, high = LABEL_FACTOR_RANGE
    factors: dict[int, float] = {}
    for i in ids:
        names = labels.get(i)
        if not names:
            continue
        shared = sum(idf(n) for n in names & anchor_labels)
        union = sum(idf(n) for n in names | anchor_labels)
        factors[i] = low + (high - low) * (shared / union)
    return factors, anchor_labels


def _anchor_labels_mode(
    pool: Sequence[_Pick],
    weights: Mapping[int, float],
    liked: Mapping[int, str],
    anchor_pool: Sequence[_Pick] | None,
    rng: random.Random,
) -> list[int]:
    """Without audio: one taste-weighted anchor. More would be drawn blind
    to each other and could come from different subgenres, whose union
    profile would then match everything equally."""
    source = list(anchor_pool) if anchor_pool else list(pool)
    picked = _balanced_track_sample(source, 1, liked, weights, 1, rng=rng)
    return [item.id for item in picked]


def _pick_audio_anchors(
    db: Session,
    pool: Sequence[_Pick],
    weights: Mapping[int, float],
    liked: Mapping[int, str],
    energy_of: Mapping[int, float],
    anchor_pool: Sequence[_Pick] | None,
    rng: random.Random,
) -> list[int]:
    analysed = [item for item in pool if item.id in energy_of]
    preferred = [item for item in (anchor_pool or ()) if item.id in energy_of]
    first = _balanced_track_sample(preferred or analysed, 1, liked, weights, rng=rng)[0]
    nearby = audio.distances_to(db, [first.id], [item.id for item in analysed])
    near = [
        item
        for item in analysed
        if item.id != first.id
        and _group_key(item) != _group_key(first)
        and nearby.get(item.id, math.inf) <= ANCHOR_NEAR_DISTANCE
        and abs(energy_of[item.id] - energy_of[first.id]) <= ANCHOR_ENERGY_BAND
    ]
    more = _balanced_track_sample(near, MAX_ANCHORS - 1, liked, weights, 1, rng=rng)
    return [first.id, *(item.id for item in more)]


def cohesive_pool(
    db: Session,
    pool: list[_Pick],
    weights: dict[int, float],
    liked: Mapping[int, str],
    limit: int,
    rng: random.Random | None,
    primary_labels: Collection[str],
    *,
    accessible: Collection[int],
    anchor_pool: Sequence[_Pick] | None = None,
) -> tuple[list[_Pick], dict[int, float], CohesionInfo]:
    """The pool a mix of `limit` tracks is drawn from, with weights reshaped
    for cohesion (see the module docstring); `weights` is not changed.
    `primary_labels` are the mix's own labels, which say nothing about how
    tracks differ; `anchor_pool` (a specified mix's full matches) is where
    anchors are drawn from while it has analysed tracks."""
    rng_ = _rng(rng)
    info = CohesionInfo(pool_before=len(pool), pool_after=len(pool))
    if not pool:
        return pool, dict(weights), info
    energy_of = audio.energies(db, [item.id for item in pool])
    new_pool = pool
    new_weights = dict(weights)
    factors: dict[int, float] = {}
    if _audio_usable(pool, energy_of, limit):
        info.mode = "audio"
        info.anchors = _pick_audio_anchors(db, pool, weights, liked, energy_of, anchor_pool, rng_)
        info.anchor_energy = statistics.fmean(energy_of[a] for a in info.anchors)
        best = {item.id for item in anchor_pool or ()}
        # Full matches are what a specified mix asked for: with enough of them
        # the filter must leave enough of them; with fewer, none is dropped.
        focus = best if len(best) >= limit * 2 else None
        protected = best if best and focus is None else frozenset()
        new_pool, factors = _select_audio(db, info, pool, weights, energy_of, limit, focus, protected)
    else:
        info.anchors = _anchor_labels_mode(pool, weights, liked, anchor_pool, rng_)
    label_factors, info.anchor_labels = _label_factors(
        db, accessible, new_pool, info.anchors, None, new_weights, primary_labels, rng_
    )
    for item in new_pool:
        new_weights[item.id] = (
            new_weights.get(item.id, 1.0) * factors.get(item.id, 1.0) * label_factors.get(item.id, 1.0)
        )
    info.pool_after = len(new_pool)
    return new_pool, new_weights, info


def cohesive_extension(
    db: Session,
    info: CohesionInfo,
    pool: list[_Pick],
    weights: dict[int, float],
    limit: int,
    rng: random.Random | None,
    primary_labels: Collection[str],
    *,
    accessible: Collection[int],
) -> tuple[list[_Pick], dict[int, float]]:
    """cohesive_pool for a further pool of the same mix (a genre mix's
    shortfall fill): the anchors, label profile and distance and energy
    limits are the ones already decided, widened further only if needed."""
    rng_ = _rng(rng)
    new_pool = pool
    new_weights = dict(weights)
    factors: dict[int, float] = {}
    energy_of = audio.energies(db, [item.id for item in pool]) if info.mode == "audio" else {}
    if info.mode == "audio" and info.filtered and _audio_usable(pool, energy_of, limit):
        new_pool, factors = _select_audio(db, info, pool, weights, energy_of, limit)
    label_factors, _profile = _label_factors(
        db, accessible, new_pool, info.anchors, info.anchor_labels, new_weights, primary_labels, rng_
    )
    for item in new_pool:
        new_weights[item.id] = (
            new_weights.get(item.id, 1.0) * factors.get(item.id, 1.0) * label_factors.get(item.id, 1.0)
        )
    return new_pool, new_weights


def log_cohesion(db: Session, kind: str, name: str, info: CohesionInfo, chosen: Sequence[_Pick]) -> None:
    """One INFO line per mix: how it was shaped and how cohesive it came out
    (share of tracks with a vector, mean pairwise audio distance, standard
    deviation of energy), to compare mixes before and after in production."""
    ids = [item.id for item in chosen]
    coverage = spread = distance = None
    if ids and audio.available(db):
        assert audio.audio_similarity is not None
        energy_of = audio.energies(db, ids)
        coverage = len(energy_of) / len(ids)
        if len(energy_of) >= 2:
            values = list(energy_of.values())
            spread = statistics.pstdev(values)
            known, matrix, _unknown = audio.audio_similarity.distance_matrix(db, ids)
            count = len(known)
            distance = float(matrix.sum()) / (count * (count - 1))
    logger.info(
        "Mix cohesion: %s %r mode %s, anchors %s, max distance %.2f, energy band %.2f%s, "
        "pool %d -> %d, chosen coverage %s, mean distance %s, energy std %s",
        kind, name, info.mode, info.anchors, info.max_distance, info.energy_band,
        "" if info.filtered else " (filter dropped)", info.pool_before, info.pool_after,
        "n/a" if coverage is None else f"{coverage:.2f}",
        "n/a" if distance is None else f"{distance:.2f}",
        "n/a" if spread is None else f"{spread:.2f}",
    )
