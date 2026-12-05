import uuid
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any
from app.utils.serializers import serialize_mongo_doc

from app.db.mongo import get_audio_db

class PlaylistService:
    def __init__(self, db):
        self.db = db
        self.audio_db = get_audio_db()

    async def _enrich_tracks_metadata(
        self, tracks: List[Dict[str, Any]], max_tracks: Optional[int] = None
    ) -> None:
        """Enrich playlist track entries in-place with canonical metadata from audio_db."""
        target_tracks = tracks[:max_tracks] if max_tracks is not None else tracks
        if self.audio_db is not None and target_tracks:
            track_ids = [t["track_id"] for t in target_tracks if "track_id" in t]
            if track_ids:
                track_docs = await self.audio_db.tracks.find(
                    {"track_id": {"$in": track_ids}}
                ).to_list(length=len(track_ids))
                track_map = {t["track_id"]: t for t in track_docs}
                for t in target_tracks:
                    meta = track_map.get(t.get("track_id"))
                    if meta:
                        t["title"] = meta.get("title") or t.get("title") or "Unknown Title"
                        t["artist"] = meta.get("artist") or t.get("artist") or "Unknown Artist"
                        t["album"] = meta.get("album") or t.get("album") or ""
                        t["cover_url"] = (
                            meta.get("cover_url")
                            or meta.get("artwork_url")
                            or t.get("cover_url")
                            or ""
                        )
                        t["duration_seconds"] = (
                            meta.get("duration_seconds") or t.get("duration_seconds") or 0
                        )
        for t in target_tracks:
            t.setdefault("title", "Unknown Title")
            t.setdefault("artist", "Unknown Artist")
            t.setdefault("album", "")
            t.setdefault("cover_url", "")
            t.setdefault("duration_seconds", 0)

    async def get_playlists(self, user_id: str) -> List[Dict[str, Any]]:
        if self.db is None:
            return []
        cursor = self.db.playlists.find({"user_id": user_id}).sort("updated_at", -1)
        docs = await cursor.to_list(length=100)
        # Enrich first 4 tracks per playlist so 4-song cover collages render even for legacy tracks
        if self.audio_db is not None and docs:
            needed_ids = list({
                t["track_id"]
                for doc in docs
                for t in doc.get("tracks", [])[:4]
                if "track_id" in t and not t.get("cover_url")
            })
            if needed_ids:
                track_docs = await self.audio_db.tracks.find(
                    {"track_id": {"$in": needed_ids}}
                ).to_list(length=len(needed_ids))
                track_map = {t["track_id"]: t for t in track_docs}
                for doc in docs:
                    for t in doc.get("tracks", [])[:4]:
                        meta = track_map.get(t.get("track_id"))
                        if meta and not t.get("cover_url"):
                            t["cover_url"] = meta.get("cover_url") or meta.get("artwork_url") or ""
        return serialize_mongo_doc(docs)

    async def get_playlist(self, user_id: str, playlist_id: str) -> Optional[Dict[str, Any]]:
        if self.db is None:
            return None
        doc = await self.db.playlists.find_one({
            "user_id": user_id,
            "playlist_id": playlist_id,
        })
        if not doc:
            return None
        await self._enrich_tracks_metadata(doc.get("tracks", []))
        return serialize_mongo_doc(doc)

    async def create_playlist(self, user_id: str, name: str, description: str = "") -> Dict[str, Any]:
        playlist_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc)
        doc = {
            "playlist_id": playlist_id,
            "user_id": user_id,
            "name": name.strip(),
            "description": description.strip(),
            "tracks": [],
            "track_count": 0,
            "created_at": now,
            "updated_at": now,
        }
        if self.db is not None:
            await self.db.playlists.insert_one(doc)
        return serialize_mongo_doc(doc)

    async def update_playlist(
        self,
        user_id: str,
        playlist_id: str,
        updates: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        if self.db is None:
            return None

        set_fields: Dict[str, Any] = {"updated_at": datetime.now(timezone.utc)}
        if "name" in updates and updates["name"] is not None:
            cleaned_name = updates["name"].strip()
            if cleaned_name:
                set_fields["name"] = cleaned_name
        if "description" in updates and updates["description"] is not None:
            set_fields["description"] = updates["description"].strip()
        if "cover_url" in updates:
            raw_cover = updates["cover_url"]
            set_fields["cover_url"] = raw_cover.strip() if isinstance(raw_cover, str) and raw_cover.strip() else None

        res = await self.db.playlists.update_one(
            {"user_id": user_id, "playlist_id": playlist_id},
            {"$set": set_fields},
        )
        if res.matched_count == 0:
            return None

        return await self.get_playlist(user_id, playlist_id)

    async def delete_playlist(self, user_id: str, playlist_id: str) -> bool:
        if self.db is None:
            return False
        res = await self.db.playlists.delete_one({"user_id": user_id, "playlist_id": playlist_id})
        return res.deleted_count > 0

    async def add_track(self, user_id: str, playlist_id: str, track_id: str, meta: Optional[Dict[str, Any]] = None) -> bool:
        if self.db is None:
            return False

        # Idempotent: avoid duplicate tracks in the same playlist
        existing = await self.db.playlists.find_one({
            "user_id": user_id,
            "playlist_id": playlist_id,
            "tracks.track_id": track_id,
        })
        if existing:
            return True

        now = datetime.now(timezone.utc)
        track_entry = {
            "track_id": track_id,
            "added_at": now,
        }
        if meta:
            if meta.get("title"):
                track_entry["title"] = meta["title"]
            if meta.get("artist"):
                track_entry["artist"] = meta["artist"]
            if meta.get("cover_url"):
                track_entry["cover_url"] = meta["cover_url"]
            if meta.get("duration_seconds") is not None:
                track_entry["duration_seconds"] = meta["duration_seconds"]

        res = await self.db.playlists.update_one(
            {"user_id": user_id, "playlist_id": playlist_id},
            {
                "$push": {"tracks": track_entry},
                "$inc": {"track_count": 1},
                "$set": {"updated_at": now},
            }
        )
        return res.modified_count > 0

    async def remove_track(self, user_id: str, playlist_id: str, track_id: str) -> bool:
        if self.db is None:
            return False
        now = datetime.now(timezone.utc)
        res = await self.db.playlists.update_one(
            {"user_id": user_id, "playlist_id": playlist_id},
            {
                "$pull": {"tracks": {"track_id": track_id}},
                "$inc": {"track_count": -1},
                "$set": {"updated_at": now},
            }
        )
        return res.modified_count > 0
