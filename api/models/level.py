from pydantic import BaseModel
from typing import List, Optional

class Level(BaseModel):
    code: str
    name: str
    imgur_url: str
    creators: List[int]
    tags: List[str]
    tournament_legal: bool = False

class LevelCreateRequest(BaseModel):
    imgur_url: str
    mode: str
    creators: List[int]   # discord IDs
    hidden: bool = False

class LegalityUpdateRequest(BaseModel):
    tournament_legal: bool

class ReviewUpdateRequest(BaseModel):
    under_review: bool


class HiddenLevelRequest(BaseModel):
    """POST /levels/hidden (compuch.gg's organizer uploads): a bot upload's Imgur link,
    plus the author shown by name, and their Discord ID when known."""
    imgur_url: str
    author_name: str
    creator_id: Optional[str] = None
    mode: str = "party"
