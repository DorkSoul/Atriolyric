"""Mix cohesion (app.discovery.cohesion): genre and specified mixes drawn
around anchors by sound and by label overlap, never dropping unanalysed tracks."""

from __future__ import annotations

import random
from unittest.mock import patch

import numpy as np
import pytest

from app import audio_similarity
from app.access import accessible_root_ids
from app.audio_analysis import store_results
from app.audio_features import ANALYSIS_VERSION, FEATURE_COUNT, FEATURE_INDEX
from app.discovery import audio
from app.discovery.cohesion import CohesionInfo, cohesive_pool, log_cohesion
from app.discovery.mixes import (
    GENRE_MIX_TRACK_LIMIT,
    _coherent_mix_tracks,
    build_specified_mix,
)
from app.discovery.sampling import _Pick
from app.library_cache import bump_library_version
from app.models import LibraryRoot, MediaItem, MediaKind, Tag, User, utcnow

SEEDS = range(10)


@pytest.fixture(autouse=True)
def _fresh_index():
    audio_similarity.audio_index.invalidate()
    with patch.object(audio_similarity.audio_index, "refresh_seconds", 0):
        yield
    audio_similarity.audio_index.invalidate()


@pytest.fixture(autouse=True)
def _no_lastfm():
    with (
        patch("app.discovery.similar.listenbrainz.similar_artists", side_effect=AssertionError("ListenBrainz called")),
        patch("app.listenbrainz_data.listenbrainz.similar_recordings", side_effect=AssertionError("ListenBrainz called")),
    ):
        yield


@pytest.fixture()
def user(db_session) -> User:
    return db_session.query(User).one()


@pytest.fixture()
def root(db_session) -> LibraryRoot:
    root = LibraryRoot(path="/cohesion-sel", display_name="Cohesion")
    db_session.add(root)
    db_session.commit()
    return root


_counter = iter(range(10**7))
BASE = np.linspace(1.0, 3.0, FEATURE_COUNT).astype(np.float32)


def _seeded(seed: int) -> random.Random:
    return random.Random(seed)  # noqa: S311 - reproducible test draws


def _tracks(db_session, root, prefix, count, *, genre="Rock", artists=10, tags=()):
    items = []
    for n in range(count):
        item = MediaItem(
            library_root_id=root.id, kind=MediaKind.track, relative_path=f"{next(_counter)}.mp3",
            title=f"{prefix} {n}", artist=f"{prefix} artist {n % artists}", genre=genre,
        )
        item.tags.extend(tags)
        db_session.add(item)
        items.append(item)
    db_session.commit()
    bump_library_version()
    return items


def _vectors(db_session, items, vectors) -> None:
    now = utcnow()
    store_results(
        db_session,
        [
            {
                "media_item_id": item.id, "version": ANALYSIS_VERSION, "analysed_at": now,
                "source_mtime": 0.0, "source_size": None, "error": None,
                "vector": np.asarray(vector, "<f4").tobytes(), "tempo_bpm": None, "loudness_db": None,
                "brightness_hz": None, "musical_key": None, "mode": None, "analysed_seconds": None,
            }
            for item, vector in zip(items, vectors, strict=True)
        ],
    )


def _group(n, seed, loud: bool):
    """Vectors of one sound: loud and dense, or quiet and sparse."""
    rng = np.random.default_rng(seed)
    vectors = BASE * (1 + 0.02 * rng.standard_normal((n, FEATURE_COUNT)))
    shift = 1.0 if loud else -1.0
    for name in ("loudness_db", "onset_strength", "centroid_hz", "rolloff_hz"):
        vectors[:, FEATURE_INDEX[name]] *= 1 + 0.9 * shift
    return vectors


def _background(db_session, root, n=200):
    """A varied rest of the library in another genre. The scale is library
    wide, and a library of only two tight groups would put them about one
    spread apart, unlike any real collection."""
    rng = np.random.default_rng(99)
    items = _tracks(db_session, root, "Other", n, genre="Jazz", artists=50)
    _vectors(db_session, items, np.abs(BASE * (1 + 0.5 * rng.standard_normal((n, FEATURE_COUNT)))))


def _two_groups(db_session, root, per_group=100):
    _background(db_session, root)
    calm = _tracks(db_session, root, "Calm", per_group, artists=25)
    loud = _tracks(db_session, root, "Loud", per_group, artists=25)
    _vectors(db_session, calm, _group(per_group, 1, False))
    _vectors(db_session, loud, _group(per_group, 2, True))
    return calm, loud


def _pool(db_session, user, genre="Rock"):
    from sqlalchemy import select

    from app.discovery.sampling import _picks

    return _picks(db_session, select(MediaItem).where(MediaItem.kind == MediaKind.track, MediaItem.genre == genre))


def test_energy_ranks_loud_above_quiet_and_median_is_zero(db_session, root):
    calm, loud = _tracks(db_session, root, "Calm", 20), _tracks(db_session, root, "Loud", 20)
    _vectors(db_session, calm, _group(20, 1, False))
    _vectors(db_session, loud, _group(20, 2, True))
    found = audio_similarity.energy(db_session, [t.id for t in calm + loud])
    assert len(found) == 40
    assert min(found[t.id] for t in loud) > max(found[t.id] for t in calm)
    assert abs(float(np.median(list(found.values())))) < 0.5
    assert audio.energies(db_session, []) == {}
    assert audio_similarity.energy(db_session, [10**6]) == {}


def test_energies_empty_without_vectors(db_session, root):
    items = _tracks(db_session, root, "Plain", 3)
    assert audio.energies(db_session, [i.id for i in items]) == {}


@pytest.mark.parametrize("seed", SEEDS)
def test_genre_mix_comes_from_one_sound_group(db_session, root, user, seed):
    calm, loud = _two_groups(db_session, root)
    calm_ids = {t.id for t in calm}
    ids = {t.id for t in _coherent_mix_tracks(db_session, user, _pool(db_session, user), "Rock", _seeded(seed))}
    assert len(ids) == GENRE_MIX_TRACK_LIMIT
    share = len(ids & calm_ids) / len(ids)
    assert share >= 0.85 or share <= 0.15


def test_thresholds_widen_when_the_near_group_is_small(db_session, root, user):
    calm = _tracks(db_session, root, "Calm", 15, artists=15)
    loud = _tracks(db_session, root, "Loud", 80, artists=40)
    _vectors(db_session, calm, _group(15, 1, False))
    _vectors(db_session, loud, _group(80, 2, True))
    pool = _pool(db_session, user)
    accessible = accessible_root_ids(db_session, user)
    saw_wider = False
    for seed in SEEDS:
        kept, _w, info = cohesive_pool(
            db_session, pool, {}, {}, 40, _seeded(seed), ["Rock"], accessible=accessible
        )
        assert info.mode == "audio"
        saw_wider = saw_wider or info.max_distance > 3.0
        assert len(kept) >= 15
        mix = _coherent_mix_tracks(db_session, user, pool, "Rock", _seeded(seed))
        assert len(mix) == 40
    assert saw_wider


def test_no_vectors_uses_labels_and_pulls_subgenre_together(db_session, root, user):
    punk, post = Tag(name="Punk"), Tag(name="Post-rock")
    db_session.add_all([punk, post])
    a = _tracks(db_session, root, "Punk", 40, artists=20, tags=[punk])
    b = _tracks(db_session, root, "Post", 40, artists=20, tags=[post])
    pool = _pool(db_session, user)
    accessible = accessible_root_ids(db_session, user)
    punk_ids = {t.id for t in a}
    with patch.object(audio_similarity.audio_index, "snapshot", side_effect=AssertionError("index loaded")):
        shares = []
        for seed in SEEDS:
            _kept, weights, info = cohesive_pool(
                db_session, pool, {}, {}, 40, _seeded(seed), ["Rock"], accessible=accessible
            )
            assert info.mode == "labels"
            assert info.pool_after == len(pool) == 80
            anchor_is_punk = info.anchors[0] in punk_ids
            same = [weights[t.id] for t in (a if anchor_is_punk else b)]
            other = [weights[t.id] for t in (b if anchor_is_punk else a)]
            assert min(same) > max(other)
            shares.append(len(_coherent_mix_tracks(db_session, user, pool, "Rock", _seeded(seed))))
    assert all(n == 40 for n in shares)
    assert len(b) == 40


def test_unanalysed_tracks_are_not_dropped_and_get_the_median(db_session, root, user):
    analysed = _tracks(db_session, root, "Ana", 40, artists=20)
    plain = _tracks(db_session, root, "Plain", 20, artists=20)
    _vectors(db_session, analysed, _group(40, 1, False))
    pool = _pool(db_session, user)
    kept, weights, info = cohesive_pool(
        db_session, pool, {}, {}, 20, _seeded(1), ["Rock"], accessible=accessible_root_ids(db_session, user)
    )
    assert info.mode == "audio"
    assert {t.id for t in plain} <= {p.id for p in kept}
    assert len({round(weights[t.id], 6) for t in plain}) == 1


def test_small_or_thin_pool_stays_in_labels_mode(db_session, root, user):
    items = _tracks(db_session, root, "Few", 10, artists=10)
    _vectors(db_session, items, _group(10, 1, False))
    kept, _w, info = cohesive_pool(
        db_session, _pool(db_session, user), {}, {}, 40, _seeded(1), ["Rock"],
        accessible=accessible_root_ids(db_session, user),
    )
    assert info.mode == "labels" and len(kept) == 10
    assert cohesive_pool(db_session, [], {}, {}, 40, None, ["Rock"], accessible=[])[2].pool_after == 0


def test_specified_mix_keeps_full_matches_first(db_session, root, user):
    tag = Tag(name="Hard")
    db_session.add(tag)
    both = _tracks(db_session, root, "Both", 50, artists=25, tags=[tag])
    only = _tracks(db_session, root, "Only", 50, artists=25)
    _vectors(db_session, both, _group(50, 1, True))
    _vectors(db_session, only, _group(50, 2, False))
    for seed in SEEDS:
        result = build_specified_mix(
            db_session, user, include=[("genre", "Rock"), ("tag", "Hard")], rng=_seeded(seed)
        )
        assert result.full_match_count == GENRE_MIX_TRACK_LIMIT
        assert {i.media_item_id for i in result.playlist.items} <= {t.id for t in both}


def test_log_line_is_one_info_record(db_session, root, user, caplog):
    calm, _loud = _two_groups(db_session, root, per_group=10)
    caplog.set_level("INFO", logger="app.discovery")
    log_cohesion(db_session, "label", "Rock", CohesionInfo(), [_Pick(t.id, t.artist) for t in calm])
    log_cohesion(db_session, "label", "Rock", CohesionInfo(filtered=False), [_Pick(10**6, "x")])
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Mix cohesion")]
    assert len(lines) == 2 and "energy std" in lines[0] and "filter dropped" in lines[1]



def test_specified_mix_never_drops_a_short_list_of_full_matches(db_session, root, user):
    """Fewer full matches than the mix holds: every one is in it, whatever it
    sounds like, and only the rest is shaped by sound."""
    _background(db_session, root)
    tag = Tag(name="Hard")
    db_session.add(tag)
    calm_full = _tracks(db_session, root, "CalmFull", 10, artists=10, tags=[tag])
    loud_full = _tracks(db_session, root, "LoudFull", 10, artists=10, tags=[tag])
    rest = _tracks(db_session, root, "Rest", 100, artists=40)
    _vectors(db_session, calm_full, _group(10, 1, False))
    _vectors(db_session, loud_full, _group(10, 2, True))
    _vectors(db_session, rest, _group(100, 3, True))
    full_ids = {t.id for t in calm_full + loud_full}
    for seed in SEEDS:
        result = build_specified_mix(
            db_session, user, include=[("genre", "Rock"), ("tag", "Hard")], rng=_seeded(seed)
        )
        assert full_ids <= {i.media_item_id for i in result.playlist.items}
        assert result.full_match_count == 20
