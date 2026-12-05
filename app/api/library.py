from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from app.dependencies import get_current_user, get_db
from app.services.library_service import LibraryService

router = APIRouter(prefix="/library", tags=["library"])

class TrackActionRequest(BaseModel):
    track_id: str = Field(..., min_length=1)

@router.get("/")
async def get_library(
    limit: int = Query(50, ge=1, le=100),
    user_id: str = Depends(get_current_user),
    db=Depends(get_db)
):
    service = LibraryService(db)
    tracks = await service.get_library_tracks(user_id, limit=limit)
    return {"tracks": tracks, "count": len(tracks)}

@router.post("/tracks")
async def save_track_to_library(
    req: TrackActionRequest,
    user_id: str = Depends(get_current_user),
    db=Depends(get_db)
):
    service = LibraryService(db)
    result = await service.add_to_library(user_id, req.track_id)
    return {"status": "saved", "track": result}

@router.delete("/tracks/{track_id}")
async def delete_track_from_library(
    track_id: str,
    user_id: str = Depends(get_current_user),
    db=Depends(get_db)
):
    service = LibraryService(db)
    removed = await service.remove_from_library(user_id, track_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Track not found in library")
    return {"status": "removed", "track_id": track_id}

@router.get("/likes")
async def get_liked_tracks(
    limit: int = Query(50, ge=1, le=100),
    user_id: str = Depends(get_current_user),
    db=Depends(get_db)
):
    tracks = await LibraryService(db).get_library_tracks(user_id, limit=limit, collection="likes")
    return {"tracks": tracks, "count": len(tracks)}

@router.post("/likes")
async def like_track(
    req: TrackActionRequest,
    user_id: str = Depends(get_current_user),
    db=Depends(get_db)
):
    track = await LibraryService(db).like_track(user_id, req.track_id)
    return {"status": "liked", "track": track}

@router.delete("/likes/{track_id}")
async def unlike_track(
    track_id: str,
    user_id: str = Depends(get_current_user),
    db=Depends(get_db)
):
    removed = await LibraryService(db).unlike_track(user_id, track_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Track not found in likes")
    return {"status": "unliked", "track_id": track_id}

@router.get("/likes/check/{track_id}")
async def check_like_status(
    track_id: str,
    user_id: str = Depends(get_current_user),
    db=Depends(get_db)
):
    liked = await LibraryService(db).is_liked(user_id, track_id)
    return {"liked": liked, "track_id": track_id}

@router.get("/check/{track_id}")
async def check_library_status(
    track_id: str,
    user_id: str = Depends(get_current_user),
    db=Depends(get_db)
):
    service = LibraryService(db)
    saved = await service.is_in_library(user_id, track_id)
    return {"saved": saved, "track_id": track_id}
