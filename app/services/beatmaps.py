"""Beatmap service for fetching and caching beatmaps from mirror or official API."""

import logging
import time
import zipfile
from collections.abc import AsyncIterator, Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, lazyload, selectinload

from app.core.config import get_settings
from app.models.beatmap import Beatmap, BeatmapSet, BeatmapStatus
from app.models.user import User
from app.services.storage import get_storage, osu_key, osz_key

logger = logging.getLogger(__name__)

# Official osu! API endpoints
OSU_API_BASE_URL = "https://osu.ppy.sh/api/v2"
OSU_TOKEN_URL = "https://osu.ppy.sh/oauth/token"

# Public beatmap CDN (no auth required)
CATBOY_CDN_URL = "https://catboy.best"

# Where .osz files are downloaded from, tried in order until one answers 200 OK.
# (name, URL of the .osz, URL of the no-video .osz or None if the mirror offers no such variant)
DOWNLOAD_MIRRORS: tuple[tuple[str, str, str | None], ...] = (
    ("catboy.best", CATBOY_CDN_URL + "/d/{id}", CATBOY_CDN_URL + "/d/{id}n"),
    ("mirror.hinamizawa.ai", "https://mirror.hinamizawa.ai/api/d/{id}", None),
    (
        "mirror.nekoha.moe",
        "https://mirror.nekoha.moe/api/download/{id}",
        "https://mirror.nekoha.moe/api/download/{id}?noVideo=1",
    ),
)


@dataclass
class BeatmapsetSearchResult:
    """Result from beatmapset search."""

    beatmapsets: list[dict[str, Any]]
    cursor_string: str | None
    total: int


@dataclass
class OAuthToken:
    """OAuth2 token with expiry tracking."""

    access_token: str
    expires_at: float  # Unix timestamp


def _generate_cover_urls(beatmapset_id: int) -> dict[str, str]:
    """Generate cover URLs from osu! assets CDN."""
    base = f"https://assets.ppy.sh/beatmaps/{beatmapset_id}/covers"
    return {
        "cover": f"{base}/cover.jpg",
        "cover@2x": f"{base}/cover@2x.jpg",
        "card": f"{base}/card.jpg",
        "card@2x": f"{base}/card@2x.jpg",
        "list": f"{base}/list.jpg",
        "list@2x": f"{base}/list@2x.jpg",
        "slimcover": f"{base}/slimcover.jpg",
        "slimcover@2x": f"{base}/slimcover@2x.jpg",
    }


LEADERBOARD_STATUSES = frozenset({"ranked", "approved", "loved"})


def _parse_status(status_str: str) -> BeatmapStatus:
    """Convert status string to BeatmapStatus enum."""
    status_map = {
        "graveyard": BeatmapStatus.GRAVEYARD,
        "wip": BeatmapStatus.WIP,
        "pending": BeatmapStatus.PENDING,
        "ranked": BeatmapStatus.RANKED,
        "approved": BeatmapStatus.APPROVED,
        "qualified": BeatmapStatus.QUALIFIED,
        "loved": BeatmapStatus.LOVED,
    }
    return status_map.get(status_str.lower(), BeatmapStatus.PENDING)


def _parse_mode(mode_str: str | int) -> int:
    """Convert mode string to mode int."""
    if isinstance(mode_str, int):
        if mode_str in {0, 1, 2, 3}:
            return mode_str
        return 0

    mode_map = {
        "osu": 0,
        "taiko": 1,
        "fruits": 2,
        "mania": 3,
    }
    return mode_map.get(mode_str.lower(), 0)


def _extract_beatmap_id_from_osu(osu_bytes: bytes) -> int | None:
    """Extract BeatmapID from .osu file contents."""
    try:
        content = osu_bytes.decode("utf-8")
    except UnicodeDecodeError:
        try:
            content = osu_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            content = osu_bytes.decode("latin-1", errors="ignore")

    for line in content.splitlines():
        stripped = line.strip()
        if not stripped.startswith("BeatmapID:"):
            continue
        _, value = stripped.split(":", 1)
        value = value.strip()
        if not value:
            return None
        try:
            return int(value)
        except ValueError:
            return None

    return None


class BeatmapService:
    """Service for fetching beatmaps with mirror or official API support.

    Supports two modes controlled by USE_BEATMAP_MIRROR env var:
    - Mirror mode (default): Uses internal mirror (requires IP whitelist)
    - Direct mode: Uses official osu! API v2 (requires API credentials)
    """

    # Class-level token cache for official API
    _osu_token: OAuthToken | None = None

    def __init__(self, db: AsyncSession | None = None):
        self.db = db
        self._http_client: httpx.AsyncClient | None = None
        self._settings = get_settings()

    async def _get_http_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client for mirror."""
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                base_url=self._settings.beatmap_mirror_url,
                timeout=15.0,
            )
        return self._http_client

    async def _get_osu_api_client(self) -> httpx.AsyncClient:
        """Get HTTP client with OAuth2 token for official osu! API."""
        token = await self._get_osu_token()
        return httpx.AsyncClient(
            base_url=OSU_API_BASE_URL,
            timeout=15.0,
            headers={"Authorization": f"Bearer {token}"},
        )

    def _get_download_client(self) -> httpx.AsyncClient:
        """Get HTTP client for the public download mirrors (no auth required)."""
        return httpx.AsyncClient(
            timeout=120.0,
            follow_redirects=True,
        )

    async def _get_osu_token(self) -> str:
        """Get valid OAuth2 token for official osu! API, refreshing if needed."""
        # Check if we have a valid cached token
        if (
            BeatmapService._osu_token
            and BeatmapService._osu_token.expires_at > time.time() + 60
        ):
            return BeatmapService._osu_token.access_token

        # Request new token using client credentials
        logger.info("Requesting new osu! API token")
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                OSU_TOKEN_URL,
                data={
                    "client_id": self._settings.osu_api_client_id,
                    "client_secret": self._settings.osu_api_client_secret,
                    "grant_type": "client_credentials",
                    "scope": "public",
                },
            )
            response.raise_for_status()
            data = response.json()

            BeatmapService._osu_token = OAuthToken(
                access_token=data["access_token"],
                expires_at=time.time() + data["expires_in"],
            )
            return BeatmapService._osu_token.access_token

    async def close(self) -> None:
        """Close HTTP client."""
        if self._http_client:
            await self._http_client.aclose()
            self._http_client = None

    @staticmethod
    async def _store(key: str, path: Path) -> None:
        """Copy a freshly cached file into the object storage; failing to do so only costs a later re-download."""
        try:
            backend = await get_storage().put_file(key, path)
            logger.info("Stored %s on %s", key, backend)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not store %s: %s", key, exc)

    async def ensure_osu_file(self, beatmap: Beatmap) -> str | None:
        """Ensure a beatmap .osu file is cached locally and return its path."""
        if beatmap.beatmapset_id is None:
            return None

        root_dir = Path(self._settings.beatmaps_path)
        osu_dir = root_dir / "osu"
        osz_dir = root_dir / "osz"
        osu_dir.mkdir(parents=True, exist_ok=True)
        osz_dir.mkdir(parents=True, exist_ok=True)

        # The files live in the object storage; this directory is only a local cache, because the PP engine
        # needs a path on disk.
        storage = get_storage()
        osu_file_path = osu_dir / f"{beatmap.id}.osu"
        if osu_file_path.exists():
            return str(osu_file_path)
        if await storage.download_to(osu_key(beatmap.id), osu_file_path):
            return str(osu_file_path)

        osz_file_path = osz_dir / f"{beatmap.beatmapset_id}.osz"
        # An archive from an earlier run may be empty or damaged: it is dropped and fetched again, never trusted.
        if osz_file_path.exists() and not zipfile.is_zipfile(osz_file_path):
            osz_file_path.unlink()
        have_osz = osz_file_path.exists() or await storage.download_to(osz_key(beatmap.beatmapset_id), osz_file_path)
        if have_osz and not zipfile.is_zipfile(osz_file_path):
            logger.warning("Stored archive of beatmapset %s is not a zip file, downloading it again", beatmap.beatmapset_id)
            osz_file_path.unlink(missing_ok=True)
            have_osz = False
        if not have_osz:
            try:
                with osz_file_path.open("wb") as osz_file:
                    async for chunk in self.download_beatmapset(beatmap.beatmapset_id):
                        osz_file.write(chunk)
            except Exception as exc:
                osz_file_path.unlink(missing_ok=True)  # never keep a half downloaded archive
                logger.error(
                    "Failed to download beatmapset %s for .osu extraction: %s",
                    beatmap.beatmapset_id,
                    exc,
                )
                return None
            if not zipfile.is_zipfile(osz_file_path):
                osz_file_path.unlink(missing_ok=True)  # do not store (or cache) what is not an archive
                logger.error("Downloaded archive of beatmapset %s is not a zip file", beatmap.beatmapset_id)
                return None
            await self._store(osz_key(beatmap.beatmapset_id), osz_file_path)

        try:
            with zipfile.ZipFile(osz_file_path, "r") as archive:
                for archive_name in archive.namelist():
                    if not archive_name.lower().endswith(".osu"):
                        continue

                    osu_bytes = archive.read(archive_name)
                    if _extract_beatmap_id_from_osu(osu_bytes) != beatmap.id:
                        continue

                    osu_file_path.write_bytes(osu_bytes)
                    await self._store(osu_key(beatmap.id), osu_file_path)
                    return str(osu_file_path)
        except Exception as exc:
            logger.error("Failed to extract .osu file for beatmap %s: %s", beatmap.id, exc)
            return None

        logger.warning(
            "Could not find beatmap id %s in beatmapset archive %s",
            beatmap.id,
            beatmap.beatmapset_id,
        )
        return None

    # ==================== Download Methods ====================

    async def download_beatmapset(
        self, beatmapset_id: int, no_video: bool = False,
    ) -> AsyncIterator[bytes]:
        """Download a beatmapset as .osz file.

        Streams the first of DOWNLOAD_MIRRORS that answers 200 OK (catboy.best, for instance, answers 403
        to some clients). Only a failure *before the first byte* moves on to the next mirror: once bytes
        have been handed to the caller an error is re-raised, as they cannot be taken back. A mirror
        without a no-video variant serves the full file instead.
        """
        failures: list[str] = []

        async with self._get_download_client() as client:
            for name, url, no_video_url in DOWNLOAD_MIRRORS:
                target = (no_video_url if no_video and no_video_url else url).format(id=beatmapset_id)
                started = False

                try:
                    async with client.stream("GET", target) as response:
                        if response.status_code != 200:
                            failures.append(f"{name}: HTTP {response.status_code}")
                            logger.warning(
                                "Download of beatmapset %s from %s failed: HTTP %s",
                                beatmapset_id,
                                name,
                                response.status_code,
                            )
                            continue

                        bad: str | None = None
                        async for chunk in response.aiter_bytes(chunk_size=8192):
                            if not started and not chunk.startswith(b"PK"):
                                bad = "not a zip archive"  # e.g. an HTML error page served with 200 OK
                                break
                            started = True
                            yield chunk
                        if started:
                            return
                        # Nothing usable came back (empty body, or not an archive): try the next mirror.
                        bad = bad or "empty response"
                        failures.append(f"{name}: {bad}")
                        logger.warning("Download of beatmapset %s from %s failed: %s", beatmapset_id, name, bad)
                except httpx.HTTPError as e:
                    if started:
                        raise
                    failures.append(f"{name}: {type(e).__name__}")
                    logger.warning(
                        "Download of beatmapset %s from %s failed: %s", beatmapset_id, name, type(e).__name__,
                    )

        raise Exception(f"Failed to download beatmapset {beatmapset_id}: {'; '.join(failures)}")

    async def _download_from_osu_api(
        self, beatmapset_id: int, no_video: bool = False,
    ) -> AsyncIterator[bytes]:
        """Download beatmapset from official osu! API (requires OAuth2).

        Currently unused - kept for future use if authenticated downloads are needed.
        """
        path = f"/beatmapsets/{beatmapset_id}/download"
        if no_video:
            path += "?noVideo=1"

        async with (
            await self._get_osu_api_client() as client,
            client.stream("GET", path) as response,
        ):
            if response.status_code != 200:
                raise Exception(
                    f"Failed to download beatmapset {beatmapset_id}: {response.status_code}",
                )
            async for chunk in response.aiter_bytes(chunk_size=8192):
                yield chunk

    async def get_beatmap(self, beatmap_id: int) -> Beatmap | None:
        """Get a beatmap by ID, fetching from external source if not in database."""
        # 1. Check local database first
        if self.db is None:
            return None
        result = await self.db.execute(
            select(Beatmap)
            .options(selectinload(Beatmap.beatmapset))
            .where(Beatmap.id == beatmap_id),
        )
        beatmap = result.scalar_one_or_none()

        if beatmap:
            return beatmap

        # 2. Fetch from external source
        logger.info(f"Beatmap {beatmap_id} not in database, fetching externally")
        if self._settings.use_beatmap_mirror:
            beatmap_data = await self._fetch_beatmap_from_mirror(beatmap_id)
        else:
            beatmap_data = await self._fetch_beatmap_from_osu_api(beatmap_id)

        if not beatmap_data:
            return None

        # 3. Cache in database and return
        beatmap = await self._cache_beatmap(beatmap_data)
        return beatmap

    async def get_beatmaps(self, beatmap_ids: Iterable[int]) -> dict[int, Beatmap]:
        """Load cached beatmaps together, then resolve cache misses through the usual source."""
        if self.db is None:
            return {}

        beatmaps: dict[int, Beatmap] = {}
        requested_ids = list(dict.fromkeys(beatmap_ids))
        for start in range(0, len(requested_ids), 500):
            ids = requested_ids[start:start + 500]
            rows = await self.db.scalars(
                select(Beatmap)
                .options(lazyload("*"), joinedload(Beatmap.beatmapset).lazyload("*"))
                .where(Beatmap.id.in_(ids)),
            )
            beatmaps.update((beatmap.id, beatmap) for beatmap in rows)

        for beatmap_id in requested_ids:
            if beatmap_id not in beatmaps:
                beatmap = await self.get_beatmap(beatmap_id)
                if beatmap is not None:
                    beatmaps[beatmap_id] = beatmap

        return beatmaps

    async def get_beatmap_by_checksum(
        self, checksum: str, filename: str | None = None,
    ) -> Beatmap | None:
        """Get a beatmap by checksum, fetching from osu! API if not in database.

        Note: Mirror doesn't support checksum lookup, only the official osu! API does.
        """
        # 1. Check local database first
        if self.db is None:
            return None

        result = await self.db.execute(
            select(Beatmap)
            .options(selectinload(Beatmap.beatmapset))
            .where(Beatmap.checksum == checksum),
        )
        beatmap = result.scalar_one_or_none()

        if beatmap:
            return beatmap

        # 2. Try osu! API lookup (only works when not using mirror)
        if not self._settings.use_beatmap_mirror:
            logger.info(f"Beatmap with checksum {checksum[:8]}... not in database, looking up via osu! API")
            beatmap_data = await self._lookup_beatmap_from_osu_api(
                checksum=checksum, filename=filename,
            )
            if beatmap_data:
                beatmap = await self._cache_beatmap(beatmap_data)
                return beatmap

        return None

    async def get_beatmapset(self, beatmapset_id: int) -> BeatmapSet | None:
        """Get a beatmapset by ID, fetching from external source if not in database."""
        # 1. Check local database first
        if self.db is None:
            return None
        result = await self.db.execute(
            select(BeatmapSet)
            .options(selectinload(BeatmapSet.beatmaps))
            .where(BeatmapSet.id == beatmapset_id),
        )
        beatmapset = result.scalar_one_or_none()

        if beatmapset:
            return beatmapset

        # 2. Fetch from external source
        logger.info(f"Beatmapset {beatmapset_id} not in database, fetching externally")
        if self._settings.use_beatmap_mirror:
            beatmapset_data = await self._fetch_beatmapset_from_mirror(beatmapset_id)
        else:
            beatmapset_data = await self._fetch_beatmapset_from_osu_api(beatmapset_id)

        if not beatmapset_data:
            return None

        # 3. Cache in database and return
        beatmapset = await self._cache_beatmapset(beatmapset_data)
        return beatmapset

    # ==================== Mirror API Methods ====================

    async def _fetch_beatmap_from_mirror(self, beatmap_id: int) -> dict[str, Any] | None:
        """Fetch beatmap data from mirror service."""
        try:
            client = await self._get_http_client()
            response = await client.get(f"/v2/beatmaps/{beatmap_id}")

            if response.status_code == 404:
                logger.debug(f"Beatmap {beatmap_id} not found on mirror")
                return None

            if response.status_code != 200:
                logger.warning(
                    f"Mirror returned {response.status_code} for beatmap {beatmap_id}",
                )
                return None

            return response.json()

        except httpx.TimeoutException:
            logger.warning(f"Timeout fetching beatmap {beatmap_id} from mirror")
            return None
        except Exception as e:
            logger.error(f"Error fetching beatmap {beatmap_id} from mirror: {e}")
            return None

    async def _fetch_beatmapset_from_mirror(
        self, beatmapset_id: int,
    ) -> dict[str, Any] | None:
        """Fetch beatmapset data from mirror service."""
        try:
            client = await self._get_http_client()
            response = await client.get(f"/v2/beatmapsets/{beatmapset_id}")

            if response.status_code == 404:
                logger.debug(f"Beatmapset {beatmapset_id} not found on mirror")
                return None

            if response.status_code != 200:
                logger.warning(
                    f"Mirror returned {response.status_code} for beatmapset {beatmapset_id}",
                )
                return None

            return response.json()

        except httpx.TimeoutException:
            logger.warning(f"Timeout fetching beatmapset {beatmapset_id} from mirror")
            return None
        except Exception as e:
            logger.error(f"Error fetching beatmapset {beatmapset_id} from mirror: {e}")
            return None

    async def _lookup_beatmap_from_mirror(self,
                                             checksum: str | None = None,
                                             filename: str | None = None,
                                             beatmap_id: int | None = None):
        """Lookup beatmapset data from mirror service."""

        try:
            client = await self._get_http_client()
            param = {}
            if checksum:
                param["checksum"] = checksum
            if filename:
                param["filename"] = filename
            if beatmap_id and beatmap_id > 0:
                param["beatmap_id"] = beatmap_id

            if not param:
                return None

            response = await client.get('/v2/beatmaps/lookup', params=param)
            if response.status_code == 404:
                logger.debug(f"Beatmap {beatmap_id} not found on mirror")
                return None

            if response.status_code == 200:
                beatmapset = response.json()
                return beatmapset

        except httpx.TimeoutException:
            logger.warning(f"Timeout fetching beatmapset {beatmap_id} from mirror")
            return None
        except Exception as e:
            logger.error(f"Error fetching beatmapset {beatmap_id} from mirror: {e}")
            return None


    # ==================== Official osu! API Methods ====================

    async def _lookup_beatmap_from_osu_api(
        self,
        checksum: str | None = None,
        filename: str | None = None,
        beatmap_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Lookup beatmap from official osu! API v2 using checksum, filename, or ID."""
        try:
            async with await self._get_osu_api_client() as client:
                params: dict[str, Any] = {}
                if beatmap_id and beatmap_id > 0:
                    params["id"] = beatmap_id
                if checksum:
                    params["checksum"] = checksum
                if filename:
                    params["filename"] = filename
                if not params:
                    return None

                response = await client.get("/beatmaps/lookup", params=params)

                if response.status_code == 404:
                    logger.debug(f"Beatmap lookup returned 404 for params {params}")
                    return None

                if response.status_code == 401:
                    # Token might be expired, clear cache and retry once
                    BeatmapService._osu_token = None
                    async with await self._get_osu_api_client() as retry_client:
                        response = await retry_client.get("/beatmaps/lookup", params=params)

                if response.status_code != 200:
                    logger.warning(
                        f"osu! API lookup returned {response.status_code} for params {params}",
                    )
                    return None

                return response.json()

        except httpx.TimeoutException:
            logger.warning("Timeout looking up beatmap from osu! API")
            return None
        except Exception as e:
            logger.error(f"Error looking up beatmap from osu! API: {e}")
            return None

    async def _fetch_beatmap_from_osu_api(
        self, beatmap_id: int,
    ) -> dict[str, Any] | None:
        """Fetch beatmap data from official osu! API v2."""
        try:
            async with await self._get_osu_api_client() as client:
                response = await client.get(f"/beatmaps/{beatmap_id}")

                if response.status_code == 404:
                    logger.debug(f"Beatmap {beatmap_id} not found on osu! API")
                    return None

                if response.status_code == 401:
                    # Token might be expired, clear cache and retry once
                    BeatmapService._osu_token = None
                    async with await self._get_osu_api_client() as retry_client:
                        response = await retry_client.get(f"/beatmaps/{beatmap_id}")

                if response.status_code != 200:
                    logger.warning(
                        f"osu! API returned {response.status_code} for beatmap {beatmap_id}",
                    )
                    return None

                return response.json()

        except httpx.TimeoutException:
            logger.warning(f"Timeout fetching beatmap {beatmap_id} from osu! API")
            return None
        except Exception as e:
            logger.error(f"Error fetching beatmap {beatmap_id} from osu! API: {e}")
            return None

    async def _fetch_beatmapset_from_osu_api(
        self, beatmapset_id: int,
    ) -> dict[str, Any] | None:
        """Fetch beatmapset data from official osu! API v2."""
        try:
            async with await self._get_osu_api_client() as client:
                response = await client.get(f"/beatmapsets/{beatmapset_id}")

                if response.status_code == 404:
                    logger.debug(f"Beatmapset {beatmapset_id} not found on osu! API")
                    return None

                if response.status_code == 401:
                    # Token might be expired, clear cache and retry once
                    BeatmapService._osu_token = None
                    async with await self._get_osu_api_client() as retry_client:
                        response = await retry_client.get(f"/beatmapsets/{beatmapset_id}")

                if response.status_code != 200:
                    logger.warning(
                        f"osu! API returned {response.status_code} for beatmapset {beatmapset_id}",
                    )
                    return None

                return response.json()

        except httpx.TimeoutException:
            logger.warning(f"Timeout fetching beatmapset {beatmapset_id} from osu! API")
            return None
        except Exception as e:
            logger.error(f"Error fetching beatmapset {beatmapset_id} from osu! API: {e}")
            return None

    async def _search_beatmapsets_osu_api(
        self,
        query: str | None = None,
        mode: int | None = None,
        status: str | None = None,
        cursor_string: str | None = None,
    ) -> BeatmapsetSearchResult:
        """Search beatmapsets using official osu! API v2."""
        try:
            async with await self._get_osu_api_client() as client:
                params: dict[str, Any] = {}
                if query:
                    params["q"] = query
                if mode is not None:
                    params["m"] = mode
                if status:
                    # Map our status to osu! API status parameter
                    status_map = {
                        "ranked": "ranked",
                        "approved": "ranked",  # osu! API groups these
                        "qualified": "qualified",
                        "loved": "loved",
                        "pending": "pending",
                        "graveyard": "graveyard",
                        "wip": "pending",
                        "leaderboard": "leaderboard",  # the client's default "Has Leaderboard"; trimmed below
                    }
                    params["s"] = status_map.get(status, "any")
                if cursor_string:
                    params["cursor_string"] = cursor_string

                response = await client.get("/beatmapsets/search", params=params)

                if response.status_code == 401:
                    BeatmapService._osu_token = None
                    async with await self._get_osu_api_client() as retry_client:
                        response = await retry_client.get(
                            "/beatmapsets/search", params=params,
                        )

                if response.status_code != 200:
                    logger.warning(f"osu! API search returned {response.status_code}")
                    return BeatmapsetSearchResult(
                        beatmapsets=[], cursor_string=None, total=0,
                    )

                data = response.json()

                # Convert osu! API format to our format
                beatmapsets = []
                for bs in data.get("beatmapsets", []):
                    beatmapsets.append(self._osu_api_to_v2_beatmapset(bs))

                return BeatmapsetSearchResult(
                    beatmapsets=beatmapsets,
                    cursor_string=data.get("cursor_string"),
                    total=data.get("total", len(beatmapsets)),
                )

        except httpx.TimeoutException:
            logger.warning("Timeout searching beatmapsets from osu! API")
            return BeatmapsetSearchResult(beatmapsets=[], cursor_string=None, total=0)
        except Exception as e:
            logger.error(f"Error searching beatmapsets from osu! API: {e}")
            return BeatmapsetSearchResult(beatmapsets=[], cursor_string=None, total=0)

    def _osu_api_to_v2_beatmapset(self, bs: dict[str, Any]) -> dict[str, Any]:
        """Convert official osu! API beatmapset to our response format."""
        beatmaps = []
        for bm in bs.get("beatmaps", []):
            mode_int = _parse_mode(bm.get("mode_int", bm.get("mode", "osu")))
            beatmaps.append({
                "id": bm.get("id"),
                "beatmapset_id": bs.get("id"),
                "version": bm.get("version", ""),
                "mode": mode_int,
                "mode_int": mode_int,
                "status": bs.get("status", "pending"),
                "difficulty_rating": bm.get("difficulty_rating", 0.0),
                "total_length": bm.get("total_length", 0),
                "cs": bm.get("cs", 5.0),
                "ar": bm.get("ar", 5.0),
                "accuracy": bm.get("accuracy", 5.0),
                "drain": bm.get("drain", 5.0),
                "bpm": bm.get("bpm", 0.0),
                "max_combo": bm.get("max_combo"),
                "checksum": bm.get("checksum"),
            })

        # Pass through covers from osu! API response
        covers = bs.get("covers", {})

        return {
            "id": bs.get("id"),
            "artist": bs.get("artist", ""),
            "artist_unicode": bs.get("artist_unicode"),
            "title": bs.get("title", ""),
            "title_unicode": bs.get("title_unicode"),
            "creator": bs.get("creator", ""),
            "user_id": bs.get("user_id"),
            "status": bs.get("status", "pending"),
            "play_count": bs.get("play_count", 0),
            "offset": bs.get("offset") or 0,
            "favourite_count": bs.get("favourite_count", 0),
            "source": bs.get("source", ""),
            "tags": bs.get("tags", ""),
            "ranked_date": bs.get("ranked_date"),
            "submitted_date": bs.get("submitted_date"),
            "last_updated": bs.get("last_updated"),
            "bpm": bs.get("bpm", 0.0),
            "preview_url": bs.get("preview_url"),
            "video": bs.get("video", False),
            "storyboard": bs.get("storyboard", False),
            "nsfw": bs.get("nsfw", False),
            "covers": covers,
            "beatmaps": beatmaps,
        }

    # ==================== Search (uses mirror cheesegull API) ====================

    async def search_beatmapsets(
        self,
        query: str | None = None,
        mode: int | None = None,
        status: str | None = None,
        sort: str = "relevance_desc",
        cursor_string: str | None = None,
    ) -> BeatmapsetSearchResult:
        """Search beatmapsets.

        Uses cheesegull API on mirror, or official osu! API v2 based on config.
        """
        result = await self._search_beatmapsets_source(query, mode, status, sort, cursor_string)
        if status == "leaderboard":
            # "Has Leaderboard" lists ranked, approved and loved maps; qualified ones have no leaderboard yet.
            result.beatmapsets = [
                bs for bs in result.beatmapsets if str(bs.get("status", "")).lower() in LEADERBOARD_STATUSES
            ]
        return result

    async def _search_beatmapsets_source(
        self,
        query: str | None,
        mode: int | None,
        status: str | None,
        sort: str,
        cursor_string: str | None,
    ) -> BeatmapsetSearchResult:
        if not self._settings.use_beatmap_mirror:
            return await self._search_beatmapsets_osu_api(
                query=query, mode=mode, status=status, cursor_string=cursor_string,
            )

        # Use mirror's cheesegull search API
        try:
            client = await self._get_http_client()

            # Convert status to cheesegull format
            cheesegull_status = None
            if status:
                status_map = {
                    "ranked": 1,
                    "approved": 2,
                    "qualified": 3,
                    "loved": 4,
                    "pending": 0,
                    "graveyard": 0,
                    "wip": 0,
                }
                cheesegull_status = status_map.get(status)

            # Parse cursor for offset
            offset = 0
            if cursor_string:
                with suppress(ValueError):
                    offset = int(cursor_string)

            params: dict[str, Any] = {
                "query": query or "",
                "offset": offset,
                "amount": 50,
            }
            if cheesegull_status is not None:
                params["status"] = cheesegull_status
            if mode is not None:
                params["mode"] = mode

            response = await client.get("/api/search", params=params)

            if response.status_code != 200:
                logger.warning(f"Mirror search returned {response.status_code}")
                return BeatmapsetSearchResult(
                    beatmapsets=[], cursor_string=None, total=0,
                )

            cheesegull_results = response.json()

            # Convert cheesegull format to osu! API v2 format
            beatmapsets = []
            for cg_set in cheesegull_results:
                beatmapset = self._cheesegull_to_v2_beatmapset(cg_set)
                if beatmapset is not None:
                    beatmapsets.append(beatmapset)

            # Calculate next cursor
            next_cursor = None
            if len(cheesegull_results) == 50:
                next_cursor = str(offset + 50)

            return BeatmapsetSearchResult(
                beatmapsets=beatmapsets,
                cursor_string=next_cursor,
                total=len(beatmapsets),
            )

        except httpx.TimeoutException:
            logger.warning("Timeout searching beatmapsets from mirror")
            return BeatmapsetSearchResult(beatmapsets=[], cursor_string=None, total=0)
        except Exception as e:
            logger.error(f"Error searching beatmapsets from mirror: {e}")
            return BeatmapsetSearchResult(beatmapsets=[], cursor_string=None, total=0)

    def _cheesegull_to_v2_beatmapset(self, cg_set: dict[str, Any]) -> dict[str, Any] | None:
        """Convert cheesegull beatmapset format to osu! API v2 format."""
        set_id = cg_set.get("SetID")
        if set_id is None:
            return None

        status_map = {
            -2: "graveyard",
            -1: "wip",
            0: "pending",
            1: "ranked",
            2: "approved",
            3: "qualified",
            4: "loved",
        }
        status = status_map.get(cg_set.get("RankedStatus", 0), "pending")

        beatmaps = []
        for cg_bm in cg_set.get("ChildrenBeatmaps", []):
            beatmaps.append({
                "id": cg_bm.get("BeatmapID"),
                "beatmapset_id": set_id,
                "version": cg_bm.get("DiffName", ""),
                "mode": cg_bm.get("Mode", 0),
                "mode_int": cg_bm.get("Mode", 0),
                "status": status,
                "difficulty_rating": cg_bm.get("DifficultyRating", 0.0),
                "total_length": cg_bm.get("TotalLength", 0),
                "cs": cg_bm.get("CS", 5.0),
                "ar": cg_bm.get("AR", 5.0),
                "accuracy": cg_bm.get("OD", 5.0),
                "drain": cg_bm.get("HP", 5.0),
                "bpm": cg_bm.get("BPM", 0.0),
                "max_combo": cg_bm.get("MaxCombo"),
                "checksum": cg_bm.get("FileMD5"),
            })

        # Generate cover URLs from osu! assets CDN
        covers = _generate_cover_urls(set_id)

        return {
            "id": set_id,
            "artist": cg_set.get("Artist", ""),
            "artist_unicode": cg_set.get("Artist"),
            "title": cg_set.get("Title", ""),
            "title_unicode": cg_set.get("Title"),
            "creator": cg_set.get("Creator", ""),
            "user_id": None,
            "status": status,
            "play_count": 0,
            "offset": cg_set.get("Offset") or 0,
            "favourite_count": cg_set.get("Favourites", 0),
            "source": cg_set.get("Source", ""),
            "tags": cg_set.get("Tags", ""),
            "ranked_date": cg_set.get("ApprovedDate"),
            "submitted_date": None,
            "last_updated": cg_set.get("LastUpdate"),
            "bpm": beatmaps[0].get("bpm", 0.0) if beatmaps else 0.0,
            "preview_url": None,
            "video": cg_set.get("HasVideo", False),
            "storyboard": False,
            "nsfw": False,
            "covers": covers,
            "beatmaps": beatmaps,
        }

    # ==================== Caching Methods ====================

    async def _cache_beatmap(self, data: dict[str, Any]) -> Beatmap:
        """Cache beatmap data in database."""
        if self.db is None:
            raise RuntimeError("Caching a beatmap requires a database session")

        result = await self.db.execute(
            select(Beatmap)
            .options(selectinload(Beatmap.beatmapset))
            .where(Beatmap.id == data["id"]),
        )
        existing = result.scalar_one_or_none()
        if existing:
            return existing

        beatmapset_id = data.get("beatmapset_id")
        if beatmapset_id:
            result = await self.db.execute(
                select(BeatmapSet).where(BeatmapSet.id == beatmapset_id),
            )
            if not result.scalar_one_or_none():
                # Fetch and cache the beatmapset too
                if self._settings.use_beatmap_mirror:
                    beatmapset_data = await self._fetch_beatmapset_from_mirror(
                        beatmapset_id,
                    )
                else:
                    beatmapset_data = await self._fetch_beatmapset_from_osu_api(
                        beatmapset_id,
                    )
                if beatmapset_data:
                    await self._cache_beatmapset(beatmapset_data)
                    # Re-check if beatmap was cached as part of beatmapset
                    result = await self.db.execute(
                        select(Beatmap)
                        .options(selectinload(Beatmap.beatmapset))
                        .where(Beatmap.id == data["id"]),
                    )
                    existing = result.scalar_one_or_none()
                    if existing:
                        return existing

        beatmap = Beatmap(
            id=data["id"],
            beatmapset_id=beatmapset_id,
            mode=_parse_mode(data.get("mode", "osu")),
            version=data.get("version", ""),
            status=_parse_status(data.get("status", "pending")),
            checksum=data.get("checksum"),
            difficulty_rating=data.get("difficulty_rating", 0.0),
            total_length=data.get("total_length", 0),
            hit_length=data.get("hit_length", 0),
            bpm=data.get("bpm", 0.0),
            cs=data.get("cs", 5.0),
            ar=data.get("ar", 5.0),
            od=data.get("accuracy", 5.0),
            hp=data.get("drain", 5.0),
            max_combo=data.get("max_combo"),
            count_circles=data.get("count_circles", 0),
            count_sliders=data.get("count_sliders", 0),
            count_spinners=data.get("count_spinners", 0),
            play_count=data.get("playcount", 0),
            pass_count=data.get("passcount", 0),
        )

        self.db.add(beatmap)
        await self.db.commit()
        await self.db.refresh(beatmap, attribute_names=["beatmapset"])

        logger.info(f"Cached beatmap {beatmap.id} in database")
        return beatmap

    async def _cache_beatmapset(self, data: dict[str, Any]) -> BeatmapSet:
        """Cache beatmapset data in database."""
        if self.db is None:
            raise RuntimeError("Caching a beatmapset requires a database session")

        result = await self.db.execute(
            select(BeatmapSet).where(BeatmapSet.id == data["id"]),
        )
        existing = result.scalar_one_or_none()
        if existing:
            return existing

        user_id = await self._resolve_existing_user_id(data.get("user_id"))
        if data.get("user_id") is not None and user_id is None:
            logger.debug(
                "Ignoring missing beatmapset owner user_id=%s for beatmapset=%s",
                data.get("user_id"),
                data["id"],
            )

        beatmapset = BeatmapSet(
            id=data["id"],
            user_id=user_id,
            artist=data.get("artist", ""),
            artist_unicode=data.get("artist_unicode"),
            title=data.get("title", ""),
            title_unicode=data.get("title_unicode"),
            creator=data.get("creator", ""),
            source=data.get("source"),
            tags=data.get("tags"),
            status=_parse_status(data.get("status", "pending")),
            bpm=data.get("bpm", 0.0),
            play_count=data.get("play_count", 0),
            offset=data.get("offset") or 0,
            favourite_count=data.get("favourite_count", 0),
            has_video=data.get("video", False),
            has_storyboard=data.get("storyboard", False),
            nsfw=data.get("nsfw", False),
        )

        self.db.add(beatmapset)

        beatmaps_data = data.get("beatmaps", [])
        existing_ids = set()
        if beatmaps_data:
            existing_ids = set(await self.db.scalars(
                select(Beatmap.id).where(Beatmap.id.in_({bm["id"] for bm in beatmaps_data})),
            ))
        for bm_data in beatmaps_data:
            if bm_data["id"] in existing_ids:
                continue
            existing_ids.add(bm_data["id"])

            beatmap = Beatmap(
                id=bm_data["id"],
                beatmapset_id=data["id"],
                mode=_parse_mode(bm_data.get("mode", "osu")),
                version=bm_data.get("version", ""),
                status=_parse_status(bm_data.get("status", "pending")),
                checksum=bm_data.get("checksum"),
                difficulty_rating=bm_data.get("difficulty_rating", 0.0),
                total_length=bm_data.get("total_length", 0),
                hit_length=bm_data.get("hit_length", 0),
                bpm=bm_data.get("bpm", 0.0),
                cs=bm_data.get("cs", 5.0),
                ar=bm_data.get("ar", 5.0),
                od=bm_data.get("accuracy", 5.0),
                hp=bm_data.get("drain", 5.0),
                max_combo=bm_data.get("max_combo"),
                count_circles=bm_data.get("count_circles", 0),
                count_sliders=bm_data.get("count_sliders", 0),
                count_spinners=bm_data.get("count_spinners", 0),
                play_count=bm_data.get("playcount", 0),
                pass_count=bm_data.get("passcount", 0),
            )
            self.db.add(beatmap)

        await self.db.commit()
        await self.db.refresh(beatmapset)

        logger.info(
            f"Cached beatmapset {beatmapset.id} with {len(beatmaps_data)} beatmaps",
        )
        return beatmapset

    async def _resolve_existing_user_id(self, user_id: Any) -> int | None:
        """Resolve user_id to an existing user or return None."""
        if user_id is None or self.db is None:
            return None

        try:
            parsed_user_id = int(user_id)
        except (TypeError, ValueError):
            return None

        result = await self.db.execute(select(User.id).where(User.id == parsed_user_id))
        if result.scalar_one_or_none() is None:
            return None

        return parsed_user_id
