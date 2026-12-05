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
    mock_db.library.find = MagicMock(return_value=_cursor([]))
    mock_db.playlists.find = MagicMock(return_value=_cursor([]))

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
