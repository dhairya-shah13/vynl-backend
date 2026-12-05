import pytest
from bson import ObjectId
from app.utils.jwt_utils import create_access_token, decode_token
from app.utils.similarity import compute_cosine_similarity
from app.utils.serializers import serialize_mongo_doc
from app.services.recommendation_engine import RecommendationEngine

def test_jwt_generation_and_decoding():
    token = create_access_token({"sub": "user-test-123"})
    assert isinstance(token, str)
    payload = decode_token(token)
    assert payload.get("sub") == "user-test-123"
    assert "exp" in payload

def test_pure_math_cosine_similarity():
    vec_a = {"energy": 0.8, "danceability": 0.7, "acousticness": 0.1}
    vec_b = {"energy": 0.8, "danceability": 0.7, "acousticness": 0.1}
    sim_identical = compute_cosine_similarity(vec_a, vec_b)
    assert round(sim_identical, 4) == 1.0

    vec_c = {"classical": 0.9}
    sim_disjoint = compute_cosine_similarity(vec_a, vec_c)
    assert sim_disjoint == 0.0

def test_serialize_mongo_doc():
    doc = {
        "_id": ObjectId(),
        "playlist_id": "pl-1",
        "nested": {"_id": ObjectId(), "name": "Favorites"},
        "tags": ["rock", "metal"],
    }
    serialized = serialize_mongo_doc(doc)
    assert "_id" not in serialized
    assert serialized["playlist_id"] == "pl-1"
    assert "_id" not in serialized["nested"]
    assert serialized["nested"]["name"] == "Favorites"

def test_recommendation_scoring():
    engine = RecommendationEngine(None, None)
    profile = {
        "user_id": "u1",
        "genre_weights": {"rock": 0.9, "pop": 0.2},
        "top_artists": ["Led Zeppelin"],
        "language_weights": {"en": 0.8},
        "feature_preferences": {"energy": 0.8, "danceability": 0.5, "acousticness": 0.2, "valence": 0.5},
    }
    rock_song = {
        "track_id": "t1",
        "title": "Kashmir",
        "artist": "Led Zeppelin",
        "genre": "rock",
        "language": "en",
        "energy": 0.85,
        "danceability": 0.45,
        "popularity_score": 0.9,
    }
    pop_song = {
        "track_id": "t2",
        "title": "Random Pop",
        "artist": "Unknown Pop Singer",
        "genre": "pop",
        "language": "es",
        "energy": 0.3,
        "popularity_score": 0.3,
    }
    rock_score = engine.score_song(profile, rock_song)
    pop_score = engine.score_song(profile, pop_song)
    assert rock_score > pop_score

def test_recommendation_diversification():
    engine = RecommendationEngine(None, None)
    scored_items = [
        {"track": {"track_id": "1", "artist": "Queen"}, "score": 0.9},
        {"track": {"track_id": "2", "artist": "Queen"}, "score": 0.85},
        {"track": {"track_id": "3", "artist": "Queen"}, "score": 0.80},  # should be excluded (max 2)
        {"track": {"track_id": "4", "artist": "Pink Floyd"}, "score": 0.75},
    ]
    results = engine.diversify_results(scored_items, limit=10)
    queen_tracks = [t for t in results if t["artist"] == "Queen"]
    assert len(queen_tracks) == 2
    assert len(results) == 3

@pytest.mark.anyio
async def test_library_and_likes_are_independent(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from app.services.library_service import LibraryService

    monkeypatch.setattr("app.services.library_service.get_audio_db", lambda: None)
    db = MagicMock()
    db.library.update_one = AsyncMock()
    db.library.delete_one = AsyncMock(return_value=MagicMock(deleted_count=1))
    db.library.find_one = AsyncMock(return_value={"track_id": "old-save"})
    db.likes.update_one = AsyncMock()
    db.likes.delete_one = AsyncMock(return_value=MagicMock(deleted_count=1))
    db.likes.find_one = AsyncMock(return_value=None)
    service = LibraryService(db)

    assert await service.is_in_library("u1", "old-save")
    assert not await service.is_liked("u1", "old-save")
    await service.add_to_library("u1", "new-save")
    assert db.library.update_one.call_args.args[1]["$setOnInsert"]["track_id"] == "new-save"
    db.likes.update_one.assert_not_called()
    await service.like_track("u1", "old-save")
    assert db.likes.update_one.call_args.args[1]["$setOnInsert"]["track_id"] == "old-save"
    assert await service.unlike_track("u1", "old-save")
    db.library.delete_one.assert_not_called()
    db.user_profiles.update_one.assert_not_called()


@pytest.mark.anyio
async def test_recommendation_taste_uses_likes_not_library_or_playlists():
    from unittest.mock import AsyncMock, MagicMock

    db = MagicMock()
    db.user_profiles.find_one = AsyncMock(return_value=None)
    history = MagicMock()
    history.sort.return_value.limit.return_value.to_list = AsyncMock(return_value=[])
    db.listening_history.find.return_value = history
    db.likes.find.return_value.to_list = AsyncMock(return_value=[{"track_id": "liked"}])
    catalog = [
        {"track_id": "liked", "genre": "rock", "artist": "Liked Artist"},
        {"track_id": "old-save", "genre": "jazz", "artist": "Saved Artist"},
    ]
    context = await RecommendationEngine(db, None)._build_user_context("u1", catalog)
    assert context["liked_track_ids"] == {"liked"}
    assert context["profile"]["genre_weights"] == {"rock": 0.45}
    assert context["profile"]["top_artists"] == ["Liked Artist"]
    db.library.find.assert_not_called()
    db.playlists.find.assert_not_called()


@pytest.mark.anyio
async def test_likes_api_and_saved_library_survive_unlike(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from httpx import ASGITransport, AsyncClient
    from app.main import app
    from app.dependencies import get_current_user, get_db

    monkeypatch.setattr("app.services.library_service.get_audio_db", lambda: None)
    db = MagicMock()
    db.__getitem__.side_effect = lambda name: getattr(db, name)
    db.likes.find.return_value.sort.return_value.limit.return_value.to_list = AsyncMock(
        return_value=[{"user_id": "u1", "track_id": "liked", "added_at": "now"}]
    )
    db.likes.update_one = AsyncMock()
    db.likes.delete_one = AsyncMock(return_value=MagicMock(deleted_count=1))
    db.likes.find_one = AsyncMock(return_value=None)
    db.library.find_one = AsyncMock(return_value={"user_id": "u1", "track_id": "old-save"})
    app.dependency_overrides[get_current_user] = lambda: "u1"
    app.dependency_overrides[get_db] = lambda: db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for prefix in ("/v1", "/api/v1"):
                assert (await client.get(f"{prefix}/library/likes")).json()["tracks"][0]["track_id"] == "liked"
                assert (await client.get(f"{prefix}/library/likes/check/old-save")).json()["liked"] is False
                assert (await client.get(f"{prefix}/library/check/old-save")).json()["saved"] is True
                assert (await client.post(f"{prefix}/library/likes", json={"track_id": "old-save"})).json()["status"] == "liked"
                assert (await client.post(f"{prefix}/library/likes", json={"track_id": ""})).status_code == 422
                assert (await client.delete(f"{prefix}/library/likes/old-save")).json()["status"] == "unliked"
            db.library.delete_one.assert_not_called()
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.anyio
async def test_playlist_creation_and_track_structure():
    from unittest.mock import AsyncMock, MagicMock
    mock_db = MagicMock()
    mock_db.playlists = MagicMock()
    mock_db.playlists.insert_one = AsyncMock()
    mock_db.playlists.find_one = AsyncMock(return_value=None)
    mock_db.playlists.update_one = AsyncMock(return_value=MagicMock(modified_count=1))

    from app.services.playlist_service import PlaylistService
    service = PlaylistService(mock_db)

    # 1. Test create playlist
    created = await service.create_playlist("user-1", "My Lo-Fi Beats")
    assert created["name"] == "My Lo-Fi Beats"
    assert created["user_id"] == "user-1"
    assert "playlist_id" in created
    assert created["track_count"] == 0

    # 2. Test add track with metadata
    meta = {
        "title": "Midnight City",
        "artist": "M83",
        "cover_url": "https://example.com/art.jpg",
        "duration_seconds": 240,
    }
    success = await service.add_track("user-1", created["playlist_id"], "track-xyz", meta=meta)
    assert success is True
    assert mock_db.playlists.update_one.called


@pytest.mark.anyio
async def test_discover_recommendations_guest_and_signed_in():
    from unittest.mock import AsyncMock, MagicMock, patch

    catalog_docs = [
        {
            "track_id": "t-pop-1",
            "apple_track_id": 1001,
            "title": "Blinding Lights",
            "artist": "The Weeknd",
            "genre": "R&B/Soul",
            "popularity_score": 0.95,
            "artwork_url": "https://img/1.jpg",
        },
        {
            "track_id": "t-pop-1-dup",
            "apple_track_id": 1001,
            "title": "Blinding Lights - The Weeknd -",
            "artist": "The Weeknd",
            "genre": "R&B/Soul",
            "popularity_score": 0.90,
            "artwork_url": "https://img/1.jpg",
        },
        {
            "track_id": "t-rock-1",
            "apple_track_id": 1002,
            "title": "Thunderstruck",
            "artist": "AC/DC",
            "genre": "Rock",
            "popularity_score": 0.85,
            "artwork_url": "https://img/2.jpg",
        },
    ]

    def _cursor(docs):
        c = MagicMock()
        c.sort = MagicMock(return_value=c)
        c.limit = MagicMock(return_value=c)
        c.to_list = AsyncMock(return_value=docs)
        return c

    mock_audio_db = MagicMock()
    mock_audio_db.tracks.find = MagicMock(side_effect=lambda *a, **kw: _cursor(catalog_docs))

    mock_db = MagicMock()
    mock_db.user_profiles.find_one = AsyncMock(
        return_value={
            "user_id": "u-signed",
            "genre_weights": {"rock": 0.9},
            "top_artists": ["AC/DC"],
        }
    )
    mock_db.listening_history.find = MagicMock(
        return_value=_cursor([{"track_id": "t-pop-1"}])
    )
    mock_db.likes.find = MagicMock(return_value=_cursor([]))

    engine = RecommendationEngine(mock_db, mock_audio_db)

    # 1. Guest receives deduplicated popular songs
    with patch.object(engine, "_fetch_streaming_discoveries", AsyncMock(return_value=[])):
        guest_feed = await engine.get_discover_recommendations(None, limit=10)
        assert guest_feed["mode"] == "popular"
        titles = [t["title"] for t in guest_feed["recommendations"]]
        assert "Blinding Lights" in titles
        assert "Blinding Lights - The Weeknd -" not in titles
        assert "Thunderstruck" in titles

    # 2. Signed-in user receives personalized & novel picks + fresh discoveries
    mock_live = [
        {
            "apple_track_id": 2001,
            "apple_music_url": "https://music.apple.com/track/2001",
            "title": "Back In Black",
            "artist": "AC/DC",
            "duration_ms": 255000,
            "artwork_url": "https://img/3.jpg",
            "genre": "Hard Rock",
        }
    ]
    with patch.object(engine, "_fetch_streaming_discoveries", AsyncMock(return_value=mock_live)):
        auth_feed = await engine.get_discover_recommendations("u-signed", limit=10)
        assert auth_feed["mode"] == "personalized"
        rec_titles = [t["title"] for t in auth_feed["recommendations"]]
        assert "Back In Black" in rec_titles
        assert "Thunderstruck" in rec_titles
        # Recently heard track should rank behind unseen picks or be filtered
        assert rec_titles.index("Thunderstruck") < rec_titles.index("Blinding Lights") if "Blinding Lights" in rec_titles else True


@pytest.mark.anyio
async def test_playlist_metadata_update():
    from unittest.mock import AsyncMock, MagicMock
    from app.services.playlist_service import PlaylistService

    stored_doc = {
        "playlist_id": "pl-edit-1",
        "user_id": "user-1",
        "name": "Old Name",
        "description": "",
        "cover_url": None,
        "tracks": [],
    }

    mock_db = MagicMock()
    mock_db.playlists = MagicMock()
    mock_db.playlists.update_one = AsyncMock(return_value=MagicMock(matched_count=1))
    mock_db.playlists.find_one = AsyncMock(
        return_value={
            **stored_doc,
            "name": "Late Night Drives",
            "description": "Chill synth",
            "cover_url": "data:image/jpeg;base64,abc",
        }
    )

    service = PlaylistService(mock_db)
    service.audio_db = None

    updated = await service.update_playlist(
        "user-1",
        "pl-edit-1",
        {
            "name": "  Late Night Drives  ",
            "description": "  Chill synth ",
            "cover_url": "data:image/jpeg;base64,abc",
        },
    )

    assert updated is not None
    assert updated["name"] == "Late Night Drives"
    assert updated["description"] == "Chill synth"
    assert updated["cover_url"] == "data:image/jpeg;base64,abc"
    set_arg = mock_db.playlists.update_one.call_args[0][1]["$set"]
    assert set_arg["name"] == "Late Night Drives"
    assert set_arg["cover_url"] == "data:image/jpeg;base64,abc"
