"""Pydantic schemas for API responses."""

from datetime import date, datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator


# User schemas
class UserCompact(BaseModel):
    """Minimal user information."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    avatar_url: str | None = None
    country_code: str = "XX"
    is_active: bool = True
    is_bot: bool = False
    is_supporter: bool = False

    @model_validator(mode="before")
    @classmethod
    def _country_from_user_model(cls, data: Any) -> Any:
        """A User row stores the country as ``country_acronym``; without this a validated row shows as "XX"."""
        if not isinstance(data, dict) and not hasattr(data, "country_code") and hasattr(data, "country_acronym"):
            return {
                "id": data.id,
                "username": data.username,
                "avatar_url": getattr(data, "avatar_url", None),
                "country_code": data.country_acronym or "XX",
                "is_active": getattr(data, "is_active", True),
                "is_bot": getattr(data, "is_bot", False),
                "is_supporter": getattr(data, "is_supporter", False),
            }
        return data


class UserLookupResponse(BaseModel):
    """Response for user lookup endpoint."""

    model_config = ConfigDict(from_attributes=True)

    users: list[UserCompact] = Field(default_factory=list)

class RankHistoryResponse(BaseModel):
    """Rank history for displaying the rank graph."""

    mode: str = "osu"
    data: list[int] = Field(default_factory=list)


class UserStatisticsResponse(BaseModel):
    """User statistics for a game mode."""

    model_config = ConfigDict(from_attributes=True)

    ranked_score: int = 0
    total_score: int = 0
    pp: float = 0.0
    global_rank: int | None = None
    global_rank_percent: float | None = None  # Percentile ranking
    country_rank: int | None = None
    is_ranked: bool = False  # Whether user has any ranked plays
    rank_history: RankHistoryResponse | None = None  # For the rank graph
    accuracy: float = Field(alias="hit_accuracy", default=100.0)
    play_count: int = 0
    play_time: int = 0
    total_hits: int = 0
    maximum_combo: int = 0
    replays_watched_by_others: int = Field(alias="replays_watched", default=0)
    grade_counts: dict[str, int] = Field(default_factory=dict)
    level: dict[str, int] = Field(default_factory=dict)


class UserAchievementResponse(BaseModel):
    """A medal the user earned (same shape as osu-web's ``user_achievements``)."""

    achieved_at: datetime
    achievement_id: int


class HistoryCount(BaseModel):
    """One point of a profile history chart (``start_date`` is the first day of the month)."""

    start_date: date
    count: int = 0


class RankHighest(BaseModel):
    rank: int
    updated_at: datetime


class Kudosu(BaseModel):
    total: int = 0
    available: int = 0


class UserResponse(UserCompact):
    """Full user profile response."""

    matchmaking_stats: list[dict] = Field(default_factory=list)
    kudosu: Kudosu = Field(default_factory=Kudosu)

    # The client only builds the profile sections listed here (and in this order).
    profile_order: list[str] = Field(
        default_factory=lambda: ["me", "recent_activity", "top_ranks", "medals", "historical", "beatmaps", "kudosu"],
    )
    team: dict | None = None
    scores_pinned_count: int = 0
    daily_challenge_user_stats: dict = Field(default_factory=dict)
    current_season_stats: dict | None = None
    badges: list[dict] = Field(default_factory=list)
    profile_pinned_badge: str | None = None
    scores_best_count: int = 0
    scores_first_count: int = 0
    scores_recent_count: int = 0
    beatmap_playcounts_count: int = 0
    monthly_playcounts: list[HistoryCount] = Field(default_factory=list)
    replays_watched_counts: list[HistoryCount] = Field(default_factory=list)
    rank_highest: RankHighest | None = None
    statistics_rulesets: dict[str, UserStatisticsResponse] | None = None

    cover_url: str | None = None
    title: str | None = None
    playmode: str = "osu"
    playstyle: list[str] | None = None
    is_restricted: bool = False
    created_at: datetime | None = Field(alias="join_date", default=None)
    last_visit: datetime | None = None
    statistics: UserStatisticsResponse | None = None
    user_achievements: list[UserAchievementResponse] = Field(default_factory=list)


class Relation(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    target_id: int
    relation_type: str  # "friend" or "block"
    mutual: bool = False
    target: UserCompact | None = None

class UserRelationResponse(BaseModel):
    """User relation response (friend or block)."""
    user_relation: Relation

# Beatmap schemas
class BeatmapCompact(BaseModel):
    """Minimal beatmap information."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    beatmapset_id: int
    version: str = Field(alias="version", default="")
    mode: int = 0
    mode_int: int = 0
    status: str = "pending"
    difficulty_rating: float = 0.0
    total_length: int = 0
    # The drain time, which is the "Length" the client shows (cards, song select); without it that reads 00:00.
    hit_length: int | None = None
    cs: float = 5.0
    ar: float = 5.0
    accuracy: float = Field( default=5.0)
    drain: float = Field( default=5.0)
    bpm: float = 0.0
    max_combo: int | None = None
    user_id: int = 0
    count_circles: int = 0
    count_sliders: int = 0
    count_spinners: int = 0
    checksum: str | None = None

    @model_validator(mode="after")
    def _fill_hit_length(self) -> "BeatmapCompact":
        if self.hit_length is None:
            self.hit_length = self.total_length
        return self


class BeatmapsetCompact(BaseModel):
    """Minimal beatmapset information."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    artist: str
    artist_unicode: str | None = None
    title: str
    title_unicode: str | None = None
    creator: str
    user_id: int = 0
    status: str = "pending"
    play_count: int = 0
    offset: int = 0
    favourite_count: int = 0
    # Whether the requesting user favourited the set (the favourite button's state); False when signed out.
    has_favourited: bool = False
    # Artwork URLs the client loads for cards/backgrounds; derived from the id unless given.
    covers: dict[str, str] | None = None

    @model_validator(mode="after")
    def _fill_covers(self) -> "BeatmapsetCompact":
        if self.covers is None:
            base = f"https://assets.ppy.sh/beatmaps/{self.id}/covers"
            self.covers = {
                name: f"{base}/{name}.jpg"
                for name in (
                    "cover", "cover@2x", "card", "card@2x", "list", "list@2x", "slimcover", "slimcover@2x",
                )
            }
        return self


class BeatmapResponse(BeatmapCompact):
    """Full beatmap response."""

    beatmapset: BeatmapsetCompact | None = None


class GetBeatmapsResponse(BaseModel):
    """Response for bulk beatmap lookup endpoint."""

    beatmaps: list[BeatmapResponse] = Field(default_factory=list)


class BeatmapsetResponse(BeatmapsetCompact):
    """Full beatmapset response with beatmaps."""

    source: str | None = None
    tags: str | None = None
    ranked_date: datetime | None = None
    submitted_date: datetime | None = None
    last_updated: datetime | None = None
    bpm: float = 0.0
    preview_url: str | None = None
    has_video: bool = False
    has_storyboard: bool = False
    nsfw: bool = False
    beatmaps: list[BeatmapCompact] = Field(default_factory=list)


# Score schemas
class ModResponse(BaseModel):
    """Mod information."""

    acronym: str
    settings: dict[str, Any] = Field(default_factory=dict)


class ScoreResponse(BaseModel):
    """Score response (matches MultiplayerScore format)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    beatmap_id: int
    ruleset_id: int
    total_score: int
    accuracy: float
    pp: float | None = None
    max_combo: int
    rank: str
    passed: bool
    ranked: bool = True
    mods: list[ModResponse] = Field(default_factory=list)
    statistics: dict[str, int] = Field(default_factory=dict)
    maximum_statistics: dict[str, int] = Field(default_factory=dict)
    ended_at: datetime | None = None
    has_replay: bool = False
    rank_global: int | None = None  # Position on beatmap leaderboard
    position: int | None = None  # Compatibility alias for lazer score submit contract
    rank_country: int | None = None  # Position on country leaderboard
    user: UserCompact | None = None
    beatmap: BeatmapCompact | None = None
    beatmapset: BeatmapsetCompact | None = None  # lists of scores show the title from here

    @model_serializer(mode="wrap")
    def _serialize_with_beatmapset(self, handler):
        data = handler(self)
        # lazer requires beatmap before beatmapset, even when beatmapset is null.
        if self.beatmap is None:
            data.pop("beatmapset", None)
        return data


class ScoreSubmissionRequest(BaseModel):
    """Score submission request body."""

    accuracy: float = Field(ge=0, le=100, allow_inf_nan=False)
    max_combo: int = Field(ge=0, le=2**31 - 1)
    mods: list[ModResponse] = Field(default_factory=list, max_length=64)
    passed: bool
    rank: str = Field(pattern=r"^(XH|X|SH|S|A|B|C|D|F)$")
    statistics: dict[str, Annotated[int, Field(ge=0, le=2**31 - 1)]] = Field(max_length=128)
    maximum_statistics: dict[str, Annotated[int, Field(ge=0, le=2**31 - 1)]] = Field(default_factory=dict, max_length=128)
    total_score: int = Field(ge=0, le=2**63 - 1)
    total_score_without_mods: int = Field(default=0, ge=0, le=2**63 - 1)
    ruleset_id: int | None = Field(default=None, ge=0, le=3)
    pp: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    pauses: list[int] = Field(default_factory=list)
    started_at: datetime | None = None
    ended_at: datetime | None = None  # Client doesn't send this in ForSubmission


class ScoreTokenResponse(BaseModel):
    """Score token response."""

    id: int
    created_at: datetime


# Multiplayer schemas
class MultiplayerPlaylistItemResponse(BaseModel):
    """Multiplayer playlist item response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    room_id: int
    beatmap_id: int
    ruleset_id: int
    required_mods: list[ModResponse] = Field(default_factory=list)
    freestyle: bool = False
    allowed_mods: list[ModResponse] = Field(default_factory=list)
    playlist_order: int = 0
    played_at: datetime | None = None
    expired: bool = False
    beatmap: BeatmapCompact | None = None


class MultiplayerRoomResponse(BaseModel):
    """Multiplayer room response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    host: UserCompact | None = None
    type: str = "head_to_head"
    status: str = "idle"
    queue_mode: str = "host_only"
    max_participants: int = 16
    participant_count: int = 0
    auto_start_duration: int = 0
    auto_skip: bool = False
    category: str | None = None
    has_password: bool = False
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    playlist: list[MultiplayerPlaylistItemResponse] = Field(default_factory=list)
    current_playlist_item: MultiplayerPlaylistItemResponse | None = None
    channel_id: int | None = None


class MultiplayerRoomCreateRequest(BaseModel):
    """Request to create a multiplayer room."""

    name: str
    password: str | None = None
    type: str = "head_to_head"
    queue_mode: str = "host_only"
    max_participants: int = 16
    auto_start_duration: int = 0
    auto_skip: bool = False
    category: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    playlist: list[dict[str, Any]] = Field(default_factory=list)


# User beatmap related schemas
class SoloScoreResponse(BaseModel):
    """Solo score response (full score with related objects)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    beatmap_id: int
    ruleset_id: int
    total_score: int
    accuracy: float
    pp: float | None = None
    max_combo: int
    rank: str
    passed: bool
    mods: list[ModResponse] = Field(default_factory=list)
    statistics: dict[str, int] = Field(default_factory=dict)
    ended_at: datetime | None = None
    has_replay: bool = False
    user: UserCompact | None = None
    beatmap: BeatmapCompact | None = None


class UserMostPlayedResponse(BaseModel):
    """User most played beatmap response."""

    model_config = ConfigDict(from_attributes=True)

    beatmap_id: int
    beatmapset_id: int
    count: int  # Number of times played
    beatmap: BeatmapCompact | None = None
    beatmapset: BeatmapsetCompact | None = None


class UserActivityResponse(BaseModel):
    """User activity response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    type: str  # "rank", "achievement", etc.
    beatmap_id: int | None = None
    mode: str = "osu"
    data: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    beatmap: BeatmapCompact | None = None


class KudosuHistoryResponse(BaseModel):
    """Kudosu history response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    beatmap_id: int | None = None
    action: str  # "give", "reset", "deny"
    amount: int
    comment: str | None = None
    post_id: int | None = None
    created_at: datetime
    beatmap: BeatmapCompact | None = None

class Statistic(BaseModel):
    ssh: int = 0
    ss: int = 0
    sh: int = 0
    s: int = 0
    a: int = 0

class RankingUserEntryResponse(BaseModel):
    """Single user entry in a ranking list."""

    rank: int
    user: UserCompact
    pp: float = 0.0
    ranked_score: int = 0
    country_code: str = "XX"
    grade_counts: Statistic = Field(default_factory=Statistic)
    hit_accuracy: float = Field(alias="accuracy", default=100.0)
    play_count: int = 0


class RankingsResponse(BaseModel):
    """Paginated rankings response."""

    ranking: list[RankingUserEntryResponse] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    per_page: int = 50
    kind: str = "performance"


class UserScoreAggregateResponse(BaseModel):
    """Aggregate ranking info for a user's score."""

    score: ScoreResponse
    position: int
    user: UserCompact
