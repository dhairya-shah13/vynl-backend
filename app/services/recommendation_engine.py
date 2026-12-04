import asyncio
import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.config import settings
from app.utils.serializers import serialize_mongo_doc
from app.utils.similarity import compute_cosine_similarity

logger = logging.getLogger(__name__)

# Curated fallback discovery seeds for cold-start signed-in users and popular guest charts
DISCOVERY_GENRE_QUERIES = [
    "new pop hits",
    "r&b soul",
    "indie alternative hits",
    "electronic chill",
    "hip hop hits",
    "bollywood hits",
]

POPULAR_GUEST_QUERIES = [
    "global top hits",
    "popular songs",
]


def _clean_title_for_key(title: str, artist: str = "") -> str:
    cleaned = (title or "").strip().lower()
    # Strip trailing " - Artist -" suffixes common in legacy stored titles
    cleaned = re.sub(r"\s*-\s*[^-]*-\s*$", "", cleaned).strip()
    if artist:
        artist_lower = artist.strip().lower()
        if artist_lower and cleaned.endswith(f"- {artist_lower}"):
            cleaned = cleaned[: -len(f"- {artist_lower}")].strip()
    cleaned = re.sub(r"\s*\(.*?\)\s*|\s*\[.*?\]\s*", " ", cleaned)
    return " ".join(cleaned.split())


def _track_dedupe_keys(track: Dict[str, Any]) -> Tuple[Optional[int], str]:
    apple_id = track.get("apple_track_id")
    try:
        apple_key = int(apple_id) if apple_id is not None else None
    except (TypeError, ValueError):
        apple_key = None

    title = track.get("title") or ""
    artist = (track.get("artist") or "").strip().lower()
    primary_artist = re.split(r"[,&]", artist)[0].strip() if artist else ""
    text_key = f"{_clean_title_for_key(title, artist)}::{primary_artist}"
    return apple_key, text_key


class RecommendationEngine:
    def __init__(self, db, audio_db):
        self.db = db
        self.audio_db = audio_db

    def _dedupe_tracks(self, tracks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        seen_apple = set()
        seen_text = set()
        unique = []
        for track in tracks:
            apple_key, text_key = _track_dedupe_keys(track)
            if apple_key is not None and apple_key in seen_apple:
                continue
            if text_key and text_key != "::" and text_key in seen_text:
                continue
            if apple_key is not None:
                seen_apple.add(apple_key)
            if text_key and text_key != "::":
                seen_text.add(text_key)
            unique.append(track)
        return unique

    async def _get_catalog(self, limit: int = 500) -> List[Dict[str, Any]]:
        if self.audio_db is None:
            return []
        cursor = self.audio_db.tracks.find({})
        docs = await cursor.to_list(length=limit)
        return self._dedupe_tracks(docs)

    async def _build_user_context(
        self, user_id: str, catalog: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Collects user taste signals from profile, library, playlists, and listening history."""
        catalog_by_id = {
            (t.get("track_id") or t.get("id")): t
            for t in catalog
            if (t.get("track_id") or t.get("id"))
        }

        user_profile: Dict[str, Any] = {}
        recent_track_ids = set()
        skipped_track_ids = set()
        liked_track_ids = set()
        playlist_track_ids = set()

        inferred_genres: Dict[str, float] = {}
        inferred_artists: List[str] = []

        if self.db is not None:
            stored_profile = await self.db.user_profiles.find_one({"user_id": user_id})
            if stored_profile:
                user_profile = dict(stored_profile)

            # History: exclude recently played & skipped tracks, boost completed artists/genres
            history_docs = (
                await self.db.listening_history.find({"user_id": user_id})
                .sort("played_at", -1)
                .limit(50)
                .to_list(length=50)
            )
            for h in history_docs:
                tid = h.get("track_id")
                if not tid:
                    continue
                recent_track_ids.add(tid)
                action = h.get("action", "")
                comp = float(h.get("completion_rate", 0.0) or 0.0)
                meta = catalog_by_id.get(tid)
                if action == "skip" or comp < 0.25:
                    skipped_track_ids.add(tid)
                elif meta:
                    g = (meta.get("genre") or "").lower().strip()
                    a = (meta.get("artist") or "").strip()
                    if g:
                        inferred_genres[g] = inferred_genres.get(g, 0.0) + 0.3
                    if a and a not in inferred_artists:
                        inferred_artists.append(a)

            # Library likes
            library_docs = await self.db.library.find({"user_id": user_id}).to_list(length=100)
            for lib in library_docs:
                tid = lib.get("track_id")
                if not tid:
                    continue
                liked_track_ids.add(tid)
                meta = catalog_by_id.get(tid) or lib
                g = (meta.get("genre") or "").lower().strip()
                a = (meta.get("artist") or "").strip()
                if g:
                    inferred_genres[g] = inferred_genres.get(g, 0.0) + 0.45
                if a and a not in inferred_artists:
                    inferred_artists.append(a)

            # Playlists
            playlist_docs = await self.db.playlists.find({"user_id": user_id}).to_list(length=50)
            for pl in playlist_docs:
                for tr in pl.get("tracks", []):
                    tid = tr.get("track_id") or tr.get("id")
                    if tid:
                        playlist_track_ids.add(tid)
                    meta = catalog_by_id.get(tid) or tr
                    g = (meta.get("genre") or "").lower().strip()
                    a = (meta.get("artist") or "").strip()
                    if g:
                        inferred_genres[g] = inferred_genres.get(g, 0.0) + 0.25
                    if a and a not in inferred_artists:
                        inferred_artists.append(a)

        # Merge stored profile with inferred signals
        genre_weights = {
            k.lower().strip(): float(v)
            for k, v in (user_profile.get("genre_weights") or {}).items()
            if isinstance(v, (int, float))
        }
        for g, w in inferred_genres.items():
            genre_weights[g] = min(1.0, genre_weights.get(g, 0.0) + w)

        top_artists = list(user_profile.get("top_artists") or [])
        for a in inferred_artists:
            if a and a not in top_artists:
                top_artists.append(a)

        enriched_profile = {
            **user_profile,
            "user_id": user_id,
            "genre_weights": genre_weights,
            "top_artists": top_artists,
            "language_weights": user_profile.get("language_weights") or {"en": 0.5},
            "feature_preferences": user_profile.get("feature_preferences")
            or {
                "danceability": 0.5,
                "energy": 0.5,
                "acousticness": 0.3,
                "valence": 0.5,
            },
            "era_weights": user_profile.get("era_weights") or {},
        }

        return {
            "profile": enriched_profile,
            "recent_track_ids": recent_track_ids,
            "skipped_track_ids": skipped_track_ids,
            "liked_track_ids": liked_track_ids,
            "playlist_track_ids": playlist_track_ids,
        }

    async def _fetch_streaming_discoveries(
        self, queries: List[str], timeout_sec: float = 3.5
    ) -> List[Dict[str, Any]]:
        """Queries the streaming service's iTunes search endpoint for fresh tracks."""
        if not settings.STREAMING_SERVICE_URL or not queries:
            return []

        base = settings.STREAMING_SERVICE_URL.rstrip("/")

        async def _fetch_one(client: httpx.AsyncClient, term: str) -> List[Dict[str, Any]]:
            try:
                res = await client.get(
                    f"{base}/api/v1/tracks/search",
                    params={"title": term},
                )
                if res.status_code == 200:
                    data = res.json()
                    if isinstance(data, list):
                        for item in data:
                            item["_query_seed"] = term
                        return data
            except Exception as exc:
                logger.debug("Discovery query '%s' failed: %s", term, exc)
            return []

        try:
            async with httpx.AsyncClient(timeout=timeout_sec) as client:
                batches = await asyncio.gather(*[_fetch_one(client, q) for q in queries])
        except Exception:
            return []

        merged: List[Dict[str, Any]] = []
        for batch in batches:
            merged.extend(batch)
        return merged

    async def get_for_you_recommendations(
        self, user_id: str, limit: int = 20
    ) -> List[Dict[str, Any]]:
        """
        Generates personalized recommendations using multi-factor content-based scoring.
        Applies recent listen filtering, skip penalties, and artist diversification.
        """
        catalog = await self._get_catalog()
        if not catalog:
            return []

        ctx = await self._build_user_context(user_id, catalog)
        user_profile = ctx["profile"]

        # Cold start fallback if user has no profile/library/history preferences yet
        if not user_profile.get("genre_weights") and not user_profile.get("top_artists"):
            return await self.get_trending(limit)

        excluded_ids = ctx["recent_track_ids"] | ctx["skipped_track_ids"]

        scored_items = []
        for song in catalog:
            track_id = song.get("track_id") or song.get("id")
            if track_id in excluded_ids:
                continue

            score = self.score_song(user_profile, song)
            if track_id not in ctx["liked_track_ids"] and track_id not in ctx["playlist_track_ids"]:
                score += 0.1
            scored_items.append({"track": song, "score": score})

        scored_items.sort(key=lambda x: x["score"], reverse=True)
        return self.diversify_results(scored_items, limit)

    async def get_discover_recommendations(
        self,
        user_id: Optional[str],
        limit: int = 18,
        refresh_seed: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Powers the Discover Music page:
        - Signed-in users: personalized, novel catalog picks + live iTunes discoveries
          tailored to their taste profile, library, playlists, and listening history.
        - Non-signed-in users: popular songs ranked from catalog + global hits.
        """
        catalog = await self._get_catalog()
        catalog_by_apple = {}
        for item in catalog:
            apple_key = item.get("apple_track_id")
            if apple_key is not None:
                try:
                    catalog_by_apple[int(apple_key)] = item
                except (TypeError, ValueError):
                    pass

        rng = random.Random(refresh_seed) if refresh_seed else random.Random()

        # Non-signed-in guests -> Popular Songs
        if not user_id:
            popular = await self.get_popular_songs(
                limit=limit, catalog=catalog, catalog_by_apple=catalog_by_apple
            )
            return {
                "mode": "popular",
                "recommendations": popular,
                "count": len(popular),
            }

        # Signed-in user -> New & Better Personalized Recommendations
        ctx = await self._build_user_context(user_id, catalog)
        profile = ctx["profile"]
        known_ids = (
            ctx["recent_track_ids"]
            | ctx["skipped_track_ids"]
            | ctx["liked_track_ids"]
            | ctx["playlist_track_ids"]
        )
        known_keys = set()
        for t in catalog:
            tid = t.get("track_id") or t.get("id")
            if tid in known_ids:
                _, text_key = _track_dedupe_keys(t)
                known_keys.add(text_key)

        has_taste = bool(profile.get("genre_weights") or profile.get("top_artists"))

        # 1. Score unseen catalog tracks
        scored_catalog: List[Dict[str, Any]] = []
        for song in catalog:
            tid = song.get("track_id") or song.get("id")
            if tid in ctx["skipped_track_ids"]:
                continue

            base_score = self.score_song(profile, song) if has_taste else float(song.get("popularity_score", 0.5) or 0.5)
            # Strongly prefer unseen / unliked tracks for Discover freshness
            is_fresh = tid not in known_ids
            novelty_bonus = 0.25 if is_fresh else -0.35
            jitter = rng.uniform(0.0, 0.08) if refresh_seed else 0.0

            enriched = dict(song)
            if not enriched.get("cover_url") and enriched.get("artwork_url"):
                enriched["cover_url"] = enriched["artwork_url"]
            if has_taste and song.get("artist") in profile.get("top_artists", []):
                enriched["recommendation_reason"] = f"Because you listen to {song.get('artist')}"
            elif has_taste and song.get("genre"):
                enriched["recommendation_reason"] = f"Matches your {song.get('genre')} vibe"
            else:
                enriched["recommendation_reason"] = "Fresh pick for you"

            scored_catalog.append({"track": enriched, "score": base_score + novelty_bonus + jitter})

        scored_catalog.sort(key=lambda x: x["score"], reverse=True)
        catalog_picks = self.diversify_results(scored_catalog, limit=max(limit, 12))

        # 2. Build personalized iTunes discovery queries for truly NEW songs
        discovery_queries: List[str] = []
        top_artists = [a for a in profile.get("top_artists", []) if a]
        sorted_genres = sorted(
            profile.get("genre_weights", {}).items(), key=lambda kv: kv[1], reverse=True
        )
        top_genres = [g for g, _ in sorted_genres if g]

        if top_artists:
            artist_sample = rng.sample(top_artists, k=min(2, len(top_artists)))
            for artist in artist_sample:
                discovery_queries.append(artist)

        if top_genres:
            genre_sample = rng.sample(top_genres, k=min(2, len(top_genres)))
            for g in genre_sample:
                discovery_queries.append(f"{g} hits")

        if len(discovery_queries) < 3:
            fallback_pool = list(DISCOVERY_GENRE_QUERIES)
            rng.shuffle(fallback_pool)
            for q in fallback_pool:
                if q not in discovery_queries:
                    discovery_queries.append(q)
                if len(discovery_queries) >= 3:
                    break

        live_candidates = await self._fetch_streaming_discoveries(discovery_queries[:3])

        fresh_discoveries: List[Dict[str, Any]] = []
        for cand in live_candidates:
            apple_key, text_key = _track_dedupe_keys(cand)
            if text_key in known_keys:
                continue

            # If already in catalog, attach its stored track_id unless already heard/liked
            stored = catalog_by_apple.get(apple_key) if apple_key is not None else None
            if stored:
                stid = stored.get("track_id") or stored.get("id")
                if stid in known_ids:
                    continue
                merged_track = dict(stored)
                if not merged_track.get("cover_url") and merged_track.get("artwork_url"):
                    merged_track["cover_url"] = merged_track["artwork_url"]
                merged_track["recommendation_reason"] = (
                    f"Matches '{cand.get('_query_seed')}'"
                    if cand.get("_query_seed")
                    else "Recommended for you"
                )
                fresh_discoveries.append(merged_track)
            else:
                duration_ms = cand.get("duration_ms") or 0
                fresh_discoveries.append(
                    {
                        "apple_track_id": cand.get("apple_track_id"),
                        "apple_music_url": cand.get("apple_music_url"),
                        "title": cand.get("title"),
                        "artist": cand.get("artist"),
                        "duration_ms": duration_ms,
                        "duration_seconds": round(duration_ms / 1000) if duration_ms else 0,
                        "artwork_url": cand.get("artwork_url"),
                        "cover_url": cand.get("artwork_url"),
                        "genre": cand.get("genre"),
                        "is_new_discovery": True,
                        "recommendation_reason": (
                            f"New {cand.get('genre')} discovery"
                            if cand.get("genre")
                            else "New discovery for you"
                        ),
                    }
                )

        # Interleave fresh discoveries and unseen catalog picks, then dedupe & diversify
        combined: List[Dict[str, Any]] = []
        idx_fresh = 0
        idx_cat = 0
        while (idx_fresh < len(fresh_discoveries) or idx_cat < len(catalog_picks)) and len(combined) < limit * 2:
            if idx_fresh < len(fresh_discoveries):
                combined.append(fresh_discoveries[idx_fresh])
                idx_fresh += 1
            if idx_cat < len(catalog_picks):
                combined.append(catalog_picks[idx_cat])
                idx_cat += 1

        deduped = self._dedupe_tracks(combined)
        diversified = self.diversify_results(
            [{"track": t, "score": 1.0} for t in deduped], limit=limit
        )

        return {
            "mode": "personalized",
            "recommendations": diversified,
            "count": len(diversified),
        }

    async def get_popular_songs(
        self,
        limit: int = 18,
        catalog: Optional[List[Dict[str, Any]]] = None,
        catalog_by_apple: Optional[Dict[int, Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """Returns popular songs for non-signed-in users."""
        if catalog is None:
            catalog = await self._get_catalog()
        if catalog_by_apple is None:
            catalog_by_apple = {}
            for item in catalog:
                ak = item.get("apple_track_id")
                if ak is not None:
                    try:
                        catalog_by_apple[int(ak)] = item
                    except (TypeError, ValueError):
                        pass

        def _popularity_rank(doc: Dict[str, Any]) -> Tuple[float, int, int]:
            pop = float(doc.get("popularity_score", 0.0) or 0.0)
            has_art = 1 if (doc.get("artwork_url") or doc.get("cover_url")) else 0
            has_genre = 1 if doc.get("genre") else 0
            return (pop, has_art, has_genre)

        ranked_catalog = sorted(catalog, key=_popularity_rank, reverse=True)
        popular_list: List[Dict[str, Any]] = []
        for song in ranked_catalog:
            item = dict(song)
            if not item.get("cover_url") and item.get("artwork_url"):
                item["cover_url"] = item["artwork_url"]
            item["recommendation_reason"] = "Popular on VYNL"
            popular_list.append(item)

        if len(popular_list) < limit:
            live_hits = await self._fetch_streaming_discoveries(POPULAR_GUEST_QUERIES)
            for cand in live_hits:
                ak = cand.get("apple_track_id")
                if ak is not None and int(ak) in catalog_by_apple:
                    continue
                duration_ms = cand.get("duration_ms") or 0
                popular_list.append(
                    {
                        "apple_track_id": cand.get("apple_track_id"),
                        "apple_music_url": cand.get("apple_music_url"),
                        "title": cand.get("title"),
                        "artist": cand.get("artist"),
                        "duration_ms": duration_ms,
                        "duration_seconds": round(duration_ms / 1000) if duration_ms else 0,
                        "artwork_url": cand.get("artwork_url"),
                        "cover_url": cand.get("artwork_url"),
                        "genre": cand.get("genre"),
                        "recommendation_reason": "Popular worldwide",
                    }
                )

        deduped = self._dedupe_tracks(popular_list)
        return self.diversify_results(
            [{"track": t, "score": 1.0} for t in deduped], limit=limit
        )

    def score_song(self, user_profile: dict, song: dict) -> float:
        """
        Computes multi-factor relevance score according to SYSTEM_DESIGN.md specifications:
        - Genre Match (0.30)
        - Artist Affinity (0.20)
        - Language Match (0.15)
        - Audio Feature Similarity (0.15)
        - Era/Recency (0.10)
        - Popularity Baseline (0.10)
        """
        # 1. Genre score
        genre = (song.get("genre") or "").lower()
        genre_weights = user_profile.get("genre_weights", {})
        genre_score = genre_weights.get(genre, 0.1)
        if genre_score == 0.1 and genre:
            for k, v in genre_weights.items():
                if k in genre or genre in k:
                    genre_score = max(genre_score, float(v))

        # 2. Artist affinity
        artist = song.get("artist") or ""
        top_artists = user_profile.get("top_artists", [])
        artist_cluster = song.get("artist_cluster")
        user_clusters = user_profile.get("artist_cluster_ids", [])

        if artist in top_artists or any(
            a.lower() in artist.lower() for a in top_artists if a
        ):
            artist_score = 1.0
        elif artist_cluster and artist_cluster in user_clusters:
            artist_score = 0.6
        else:
            artist_score = 0.1

        # 3. Language score
        song_lang = (song.get("language") or "en").lower()
        lang_weights = user_profile.get("language_weights", {"en": 0.5})
        lang_score = lang_weights.get(song_lang, 0.2)

        # 4. Audio feature similarity
        song_features = {
            "danceability": float(song.get("danceability", 0.5)),
            "energy": float(song.get("energy", 0.5)),
            "acousticness": float(song.get("acousticness", 0.3)),
            "valence": float(song.get("valence", 0.5)),
        }
        user_features = user_profile.get(
            "feature_preferences",
            {
                "danceability": 0.5,
                "energy": 0.5,
                "acousticness": 0.3,
                "valence": 0.5,
            },
        )
        audio_sim = compute_cosine_similarity(song_features, user_features)

        # 5. Era score
        era = song.get("era", "2020s")
        era_score = user_profile.get("era_weights", {}).get(era, 0.5)

        # 6. Popularity score
        popularity = float(song.get("popularity_score", 0.5))

        total_score = (
            (0.30 * genre_score)
            + (0.20 * artist_score)
            + (0.15 * lang_score)
            + (0.15 * audio_sim)
            + (0.10 * era_score)
            + (0.10 * popularity)
        )
        return round(total_score, 4)

    def diversify_results(self, scored_items: List[dict], limit: int) -> List[Dict[str, Any]]:
        """Restricts repetitive artist clusters to max 2 tracks per artist for catalog diversity."""
        artist_counts: Dict[str, int] = {}
        final_tracks = []

        for item in scored_items:
            if len(final_tracks) >= limit:
                break
            track = item["track"]
            artist = track.get("artist", "unknown")
            if artist_counts.get(artist, 0) < 2:
                final_tracks.append(track)
                artist_counts[artist] = artist_counts.get(artist, 0) + 1

        return serialize_mongo_doc(final_tracks)

    async def get_trending(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Fallback catalog items sorted by global popularity score."""
        if self.audio_db is None:
            return []
        cursor = self.audio_db.tracks.find({}).sort("popularity_score", -1).limit(limit * 2)
        docs = await cursor.to_list(length=limit * 2)
        deduped = self._dedupe_tracks(docs)[:limit]
        return serialize_mongo_doc(deduped)

    async def get_track_radio(self, seed_track_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Instant track radio: finds songs with similar genre, energy, and acoustic profile."""
        if self.audio_db is None:
            return []
        seed = await self.audio_db.tracks.find_one({"track_id": seed_track_id})
        if not seed:
            return await self.get_trending(limit)

        seed_features = {
            "danceability": float(seed.get("danceability", 0.5)),
            "energy": float(seed.get("energy", 0.5)),
            "acousticness": float(seed.get("acousticness", 0.3)),
            "valence": float(seed.get("valence", 0.5)),
        }
        seed_genre = seed.get("genre", "")

        cursor = self.audio_db.tracks.find({"track_id": {"$ne": seed_track_id}})
        candidates = self._dedupe_tracks(await cursor.to_list(length=200))

        ranked = []
        for c in candidates:
            c_features = {
                "danceability": float(c.get("danceability", 0.5)),
                "energy": float(c.get("energy", 0.5)),
                "acousticness": float(c.get("acousticness", 0.3)),
                "valence": float(c.get("valence", 0.5)),
            }
            sim = compute_cosine_similarity(seed_features, c_features)
            genre_bonus = 0.3 if c.get("genre") == seed_genre else 0.0
            score = sim + genre_bonus
            ranked.append({"track": c, "score": score})

        ranked.sort(key=lambda x: x["score"], reverse=True)
        return self.diversify_results(ranked, limit)
