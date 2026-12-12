#!/usr/bin/env python3
"""lp — add vinyl LPs by your favourite artists to Discogs.

The script reads a TOML config, finds every Vinyl LP release for each listed
artist, groups pressings by album (Discogs master release) and adds one release
per album to a collection folder.  It can also add the same releases to your
wantlist.

Standard library only; requires Python 3.11+ for ``tomllib``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

API_BASE = "https://api.discogs.com"
WEB_BASE = "https://www.discogs.com"
USER_AGENT = "lp-collection-script/1.0 +https://github.com/cats-of-the-world/lp"
DEFAULT_MIN_INTERVAL = 1.05  # Discogs allows 60 authenticated requests/minute
PER_PAGE = 100
MAX_PAGES = 100  # Discogs search stops at page 100
TOKEN_HELP = "https://www.discogs.com/settings/developers"
PICK_MODES = ("most_owned", "earliest")

Transport = Callable[
    [str, str, Mapping[str, str], bytes | None],
    tuple[int, Mapping[str, str], bytes],
]


class ConfigError(Exception):
    """The config or command line is not usable."""


class DiscogsError(Exception):
    """The Discogs API returned an error or could not be reached."""


@dataclass(frozen=True)
class Artist:
    name: str | None = None
    discogs_id: int | None = None

    def __post_init__(self) -> None:
        if self.name is not None:
            object.__setattr__(self, "name", self.name.strip())
        if self.discogs_id is not None and (
            not isinstance(self.discogs_id, int)
            or isinstance(self.discogs_id, bool)
            or self.discogs_id <= 0
        ):
            raise ConfigError("artist id must be a positive integer")
        if self.discogs_id is None and not self.name:
            raise ConfigError("each artist needs a name or an id")

    def label(self) -> str:
        return self.name or f"artist {self.discogs_id}"


@dataclass
class Config:
    username: str | None = None
    token: str | None = None
    folder: int | str = 1
    wantlist: bool = False
    one_per_album: bool = True
    pick: str = "most_owned"
    include_unofficial: bool = False
    countries: tuple[str, ...] = ()
    max_per_artist: int = 0
    artists: list[Artist] = field(default_factory=list)


def _bool_option(data: Mapping[str, Any], key: str, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"config option {key!r} must be true or false")
    return value


def _int_option(
    data: Mapping[str, Any], key: str, default: int, minimum: int = 0
) -> int:
    value = data.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ConfigError(f"config option {key!r} must be an integer >= {minimum}")
    return value


def load_config(path: Path) -> Config:
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc

    if not isinstance(data, Mapping):
        raise ConfigError(f"{path}: expected a TOML table")

    if "token" in data:
        raise ConfigError(
            "config.toml must not contain 'token'; set DISCOGS_TOKEN in the "
            "environment or in a .env file"
        )
    username = os.environ.get("DISCOGS_USERNAME") or data.get("username")
    if username is not None and not isinstance(username, str):
        raise ConfigError("config option 'username' must be a string")
    token = os.environ.get("DISCOGS_TOKEN")

    folder = data.get("folder", 1)
    if isinstance(folder, bool) or not isinstance(folder, (int, str)):
        raise ConfigError("config option 'folder' must be an id or a folder name")

    pick = data.get("pick", "most_owned")
    if pick not in PICK_MODES:
        raise ConfigError(
            "config option 'pick' must be one of " + ", ".join(PICK_MODES)
        )

    countries_raw = data.get("countries", [])
    if isinstance(countries_raw, str):
        countries_raw = [countries_raw]
    if not isinstance(countries_raw, list) or not all(
        isinstance(item, str) for item in countries_raw
    ):
        raise ConfigError("config option 'countries' must be a list of strings")
    countries = tuple(item.strip() for item in countries_raw if item.strip())

    raw_artists = data.get("artists", [])
    if not isinstance(raw_artists, list):
        raise ConfigError("config option 'artists' must be a list")

    artists: list[Artist] = []
    for item in raw_artists:
        if isinstance(item, str):
            if not item.strip():
                continue
            artists.append(Artist(name=item))
            continue
        if not isinstance(item, Mapping):
            raise ConfigError("each entry in 'artists' must be a string or a table")
        name = item.get("name")
        discogs_id = item.get("id")
        if name is not None and not isinstance(name, str):
            raise ConfigError("artist 'name' must be a string")
        if discogs_id is not None and (
            not isinstance(discogs_id, int)
            or isinstance(discogs_id, bool)
            or discogs_id <= 0
        ):
            raise ConfigError("artist 'id' must be a positive integer")
        artists.append(Artist(name=name, discogs_id=discogs_id))

    return Config(
        username=username,
        token=token,
        folder=folder,
        wantlist=_bool_option(data, "wantlist", False),
        one_per_album=_bool_option(data, "one_per_album", True),
        pick=pick,
        include_unofficial=_bool_option(data, "include_unofficial", False),
        countries=countries,
        max_per_artist=_int_option(data, "max_per_artist", 0),
        artists=artists,
    )


ENV_FILE_PREFIXES = ("DISCOGS_", "LP_")


def locate_env_file(explicit: Path | None) -> Path | None:
    if explicit is not None:
        path = explicit.expanduser()
        if not path.is_file():
            raise ConfigError(f"env file not found: {path}")
        return path
    env_path = os.environ.get("LP_ENV_FILE")
    if env_path:
        path = Path(env_path).expanduser()
        if not path.is_file():
            raise ConfigError(f"env file not found: {path}")
        return path
    candidates = (
        Path.cwd() / ".env",
        Path(__file__).resolve().parent / ".env",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _unescape_double_quoted(value: str) -> str:
    escapes = {
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "\\": "\\",
        '"': '"',
    }
    result: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == "\\" and index + 1 < len(value):
            escaped = value[index + 1]
            if escaped in escapes:
                result.append(escapes[escaped])
                index += 2
                continue
        result.append(char)
        index += 1
    return "".join(result)


def parse_env_file(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"could not read env file {path}: {exc}") from exc

    values: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            raise ConfigError(f"{path}:{number}: expected KEY=VALUE")
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or not key.isidentifier():
            raise ConfigError(f"{path}:{number}: invalid variable name {key!r}")
        value = value.strip()
        if value.startswith(("'", '"')):
            quote = value[0]
            index = 1
            parsed: list[str] = []
            while index < len(value):
                char = value[index]
                if quote == '"' and char == "\\" and index + 1 < len(value):
                    parsed.append(char)
                    parsed.append(value[index + 1])
                    index += 2
                    continue
                if char == quote:
                    break
                parsed.append(char)
                index += 1
            else:
                raise ConfigError(f"{path}:{number}: unterminated {quote} value")
            remainder = value[index + 1 :].strip()
            if remainder and not remainder.startswith("#"):
                raise ConfigError(
                    f"{path}:{number}: unexpected text after quoted value"
                )
            value = "".join(parsed)
            if quote == '"':
                value = _unescape_double_quoted(value)
        else:
            for marker in (" #", "\t#"):
                index = value.find(marker)
                if index != -1:
                    value = value[:index]
                    break
            value = value.strip()
        values[key] = value
    return values


def apply_env_file(path: Path) -> None:
    for key, value in parse_env_file(path).items():
        if key.startswith(ENV_FILE_PREFIXES):
            os.environ.setdefault(key, value)


def locate_config(explicit: Path | None) -> Path | None:
    if explicit is not None:
        path = explicit.expanduser()
        if not path.is_file():
            raise ConfigError(f"config file not found: {path}")
        return path
    env_path = os.environ.get("LP_CONFIG")
    if env_path:
        path = Path(env_path).expanduser()
        if not path.is_file():
            raise ConfigError(f"config file not found: {path}")
        return path
    candidates = (
        Path.cwd() / "config.toml",
        Path(__file__).resolve().parent / "config.toml",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _decode_json(raw: bytes) -> Any:
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw.decode("utf-8", "replace")


def _retry_after(headers: Mapping[str, str]) -> float | None:
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        return max(1.0, float(value))
    except (TypeError, ValueError):
        return None


def _quote(value: str) -> str:
    return urllib.parse.quote(value, safe="")


class Discogs:
    """Small Discogs API v2 client with throttling and retries."""

    def __init__(
        self,
        username: str,
        token: str,
        *,
        base: str = API_BASE,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        transport: Transport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        verbose: bool = False,
    ) -> None:
        self.username = username or ""
        self.token = token or ""
        self.base = base.rstrip("/")
        self.min_interval = min_interval
        self._transport = transport or self._default_transport
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        self.verbose = verbose

    @staticmethod
    def _default_transport(
        method: str,
        url: str,
        headers: Mapping[str, str],
        data: bytes | None,
    ) -> tuple[int, Mapping[str, str], bytes]:
        request = urllib.request.Request(
            url, data=data, headers=dict(headers), method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return (
                    response.status,
                    {key.lower(): value for key, value in response.headers.items()},
                    response.read(),
                )
        except urllib.error.HTTPError as exc:
            return (
                exc.code,
                {key.lower(): value for key, value in exc.headers.items()},
                exc.read(),
            )

    def _throttle(self) -> None:
        now = self._clock()
        if self._last_request is not None:
            wait = self.min_interval - (now - self._last_request)
            if wait > 0:
                self._sleep(wait)
                now = self._clock()
        self._last_request = now

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        allow: Iterable[int] = (),
        retries: int = 4,
    ) -> tuple[int, Any]:
        url = self.base + path
        if params:
            query = urllib.parse.urlencode(
                {key: value for key, value in params.items() if value is not None}
            )
            if query:
                url += "?" + query

        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Discogs token={self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        if self.verbose:
            print(f"{method} {url}", file=sys.stderr)

        allowed = set(allow)
        for attempt in range(retries + 1):
            self._throttle()
            try:
                status, response_headers, raw = self._transport(
                    method, url, headers, data
                )
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt >= retries:
                    raise DiscogsError(
                        f"{method} {url} failed: {exc}"
                    ) from exc
                self._sleep(min(2**attempt, 30))
                continue

            payload = _decode_json(raw)

            if status == 429 or status >= 500:
                if attempt >= retries:
                    message = (
                        payload.get("message")
                        if isinstance(payload, Mapping)
                        else str(payload)[:200]
                    )
                    raise DiscogsError(
                        f"Discogs API {status} for {method} {url}: {message}"
                    )
                delay = _retry_after(response_headers)
                self._sleep(delay if delay is not None else min(2**attempt, 30))
                continue

            if status >= 400 and status not in allowed:
                message = (
                    payload.get("message")
                    if isinstance(payload, Mapping)
                    else str(payload)[:200]
                )
                raise DiscogsError(
                    f"Discogs API {status} for {method} {url}: {message}"
                )
            return status, payload

        raise DiscogsError(f"{method} {url} failed after {retries + 1} attempts")

    def identity(self) -> Mapping[str, Any]:
        return self.request("GET", "/oauth/identity")[1]

    def folders(self) -> list[Mapping[str, Any]]:
        path = f"/users/{_quote(self.username)}/collection/folders"
        return list(self.request("GET", path)[1].get("folders") or [])

    def find_artists(self, name: str) -> list[Mapping[str, Any]]:
        _, payload = self.request(
            "GET",
            "/database/search",
            params={"q": name, "type": "artist", "per_page": 50},
        )
        return [
            result
            for result in payload.get("results") or []
            if result.get("type") == "artist"
        ]

    def artist(self, artist_id: int) -> Mapping[str, Any]:
        return self.request("GET", f"/artists/{artist_id}")[1]

    def resolve_artist(self, artist: Artist) -> tuple[int, str]:
        if artist.discogs_id is not None:
            payload = self.artist(artist.discogs_id)
            name = payload.get("name") or artist.name or f"artist {artist.discogs_id}"
            return artist.discogs_id, str(name)

        assert artist.name is not None
        results = self.find_artists(artist.name)
        exact = [
            result
            for result in results
            if str(result.get("title", "")).casefold() == artist.name.casefold()
        ]
        if len(exact) == 1:
            return int(exact[0]["id"]), str(exact[0]["title"])
        if not results:
            raise ConfigError(f"no Discogs artist found for {artist.name!r}")
        choices = ", ".join(
            f'{result.get("id")}: {result.get("title")}'
            for result in (exact or results)[:10]
        )
        raise ConfigError(
            f"could not resolve {artist.name!r} to exactly one artist ({choices}); "
            "set an explicit id in config.toml"
        )

    def search_releases(self, artist_name: str) -> Iterable[Mapping[str, Any]]:
        page = 1
        while page <= MAX_PAGES:
            _, payload = self.request(
                "GET",
                "/database/search",
                params={
                    "artist": artist_name,
                    "type": "release",
                    "format": "Vinyl",
                    "per_page": PER_PAGE,
                    "page": page,
                },
            )
            for result in payload.get("results") or []:
                if result.get("type") == "release":
                    yield result

            pagination = payload.get("pagination") or {}
            pages = int(pagination.get("pages") or 1)
            if page >= pages:
                return
            page += 1
        print(
            f"warning: stopped after {MAX_PAGES} result pages for {artist_name!r}",
            file=sys.stderr,
        )

    def add_to_collection(
        self, release_id: int, folder: int
    ) -> tuple[int, Any]:
        path = (
            f"/users/{_quote(self.username)}/collection/folders/"
            f"{int(folder)}/releases/{int(release_id)}"
        )
        return self.request("POST", path, allow=(409,))

    def add_to_wantlist(self, release_id: int) -> tuple[int, Any]:
        path = f"/users/{_quote(self.username)}/wants/{int(release_id)}"
        return self.request("PUT", path, body={}, allow=(409,))


def format_tokens(result: Mapping[str, Any]) -> list[str]:
    value = result.get("format")
    if isinstance(value, str):
        parts = value.split(",")
    elif isinstance(value, list):
        parts = [str(item) for item in value]
    else:
        parts = []
    return [part.strip().casefold() for part in parts if part.strip()]


def year_value(result: Mapping[str, Any]) -> int | None:
    raw = result.get("year")
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def community_have(result: Mapping[str, Any]) -> int:
    community = result.get("community")
    if not isinstance(community, Mapping):
        return 0
    try:
        return int(community.get("have") or 0)
    except (TypeError, ValueError):
        return 0


def user_flags(result: Mapping[str, Any]) -> tuple[bool, bool]:
    data = result.get("user_data")
    if not isinstance(data, Mapping):
        return False, False
    return bool(data.get("in_collection")), bool(data.get("in_wantlist"))


def album_key(result: Mapping[str, Any]) -> tuple[str, int]:
    master_id = result.get("master_id")
    if isinstance(master_id, int) and not isinstance(master_id, bool) and master_id > 0:
        return "master", master_id
    return "release", int(result["id"])


def choose_release(
    group: list[Mapping[str, Any]], pick: str = "most_owned"
) -> Mapping[str, Any]:
    if pick == "earliest":
        return min(
            group,
            key=lambda result: (
                year_value(result) if year_value(result) is not None else 9999,
                -community_have(result),
                int(result["id"]),
            ),
        )
    return max(
        group,
        key=lambda result: (
            community_have(result),
            -(year_value(result) if year_value(result) is not None else 9999),
            -int(result["id"]),
        ),
    )


def build_groups(
    results: Iterable[Mapping[str, Any]], cfg: Config
) -> tuple[dict[tuple[str, int], list[Mapping[str, Any]]], Counter[str]]:
    groups: dict[tuple[str, int], list[Mapping[str, Any]]] = {}
    skipped: Counter[str] = Counter()
    allowed_countries = {country.casefold() for country in cfg.countries}

    for result in results:
        release_id = result.get("id")
        if (
            not isinstance(release_id, int)
            or isinstance(release_id, bool)
            or release_id <= 0
        ):
            skipped["invalid"] += 1
            continue

        tokens = format_tokens(result)
        if "vinyl" not in tokens or "lp" not in tokens:
            skipped["not_lp"] += 1
            continue
        if not cfg.include_unofficial and "unofficial release" in tokens:
            skipped["unofficial"] += 1
            continue
        if allowed_countries:
            country = str(result.get("country") or "").casefold()
            if country not in allowed_countries:
                skipped["country"] += 1
                continue

        key = album_key(result) if cfg.one_per_album else ("release", release_id)
        groups.setdefault(key, []).append(result)

    return groups, skipped


def format_label(result: Mapping[str, Any]) -> str:
    value = result.get("format")
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    return ""


def display_title(result: Mapping[str, Any], artist_name: str) -> str:
    title = str(result.get("title") or "").strip()
    prefix = f"{artist_name} - "
    if title.casefold().startswith(prefix.casefold()):
        title = title[len(prefix) :].strip()
    return title or str(result.get("title") or "")


def release_link(result: Mapping[str, Any]) -> str:
    uri = result.get("uri")
    if isinstance(uri, str) and uri:
        return WEB_BASE + uri if uri.startswith("/") else uri
    return f"{WEB_BASE}/release/{result['id']}"


def resolve_folder(client: Discogs, folder: int | str) -> int:
    if isinstance(folder, int):
        resolved = folder
    else:
        text = str(folder).strip()
        if text.isdigit():
            resolved = int(text)
        else:
            folders = client.folders()
            for entry in folders:
                if str(entry.get("name", "")).casefold() == text.casefold():
                    resolved = int(entry["id"])
                    break
            else:
                available = ", ".join(
                    f'{entry.get("name")} ({entry.get("id")})'
                    for entry in folders
                )
                raise ConfigError(
                    f"collection folder {folder!r} not found; available: {available}"
                )

    if resolved < 1:
        raise ConfigError(
            "folder 0 is the read-only 'All' folder; use folder 1 or a folder name"
        )
    return resolved


def make_client(
    cfg: Config, *, verbose: bool = False, need_username: bool = True
) -> Discogs:
    if not cfg.token:
        raise ConfigError(
            "DISCOGS_TOKEN is not set; put it in .env (see .env.example) or "
            f"export it. Create a token at {TOKEN_HELP}"
        )
    client = Discogs(cfg.username or "", cfg.token, verbose=verbose)
    if need_username and not client.username:
        identity = client.identity()
        username = identity.get("username")
        if not username:
            raise DiscogsError("could not determine the Discogs username from the token")
        client.username = str(username)
    return client


def sync(
    cfg: Config,
    args: argparse.Namespace,
    *,
    client: Discogs | None = None,
    out: Callable[[str], None] = print,
) -> int:
    if not cfg.artists:
        raise ConfigError(
            "no artists configured; add names under 'artists' in config.toml"
        )
    if cfg.pick not in PICK_MODES:
        raise ConfigError("pick must be one of " + ", ".join(PICK_MODES))
    if args.limit < 0:
        raise ConfigError("--limit must be >= 0")
    if cfg.max_per_artist < 0:
        raise ConfigError("max_per_artist must be >= 0")

    client = client or make_client(cfg, verbose=args.verbose)
    folder = resolve_folder(client, cfg.folder)

    remaining = args.limit or None
    seen: set[tuple[str, int]] = set()
    added = existing = wanted_added = wanted_existing = 0
    failures = 0
    stopped = False

    for artist in cfg.artists:
        try:
            artist_id, artist_name = client.resolve_artist(artist)
        except (ConfigError, DiscogsError) as exc:
            out(f"! {artist.label()}: {exc}")
            failures += 1
            continue

        out(f"\n{artist_name} (Discogs artist {artist_id})")
        try:
            groups, skipped = build_groups(client.search_releases(artist_name), cfg)
        except (ConfigError, DiscogsError) as exc:
            out(f"! {artist_name}: {exc}")
            failures += 1
            continue

        ordered = sorted(
            groups.items(),
            key=lambda item: (
                min(
                    year_value(result) if year_value(result) is not None else 9999
                    for result in item[1]
                ),
                str(choose_release(item[1], cfg.pick).get("title", "")).casefold(),
            ),
        )
        if cfg.max_per_artist:
            ordered = ordered[: cfg.max_per_artist]

        notes = []
        if skipped["not_lp"]:
            notes.append(f'{skipped["not_lp"]} non-LP vinyl')
        if skipped["unofficial"]:
            notes.append(f'{skipped["unofficial"]} unofficial')
        if skipped["country"]:
            notes.append(f'{skipped["country"]} other countries')
        if skipped["invalid"]:
            notes.append(f'{skipped["invalid"]} invalid')
        summary = f"  {len(groups)} matching album(s)"
        if notes:
            summary += "; skipped " + ", ".join(notes)
        out(summary)

        for group_key, group in ordered:
            if group_key in seen:
                continue
            seen.add(group_key)

            picked = choose_release(group, cfg.pick)
            owned = any(user_flags(result)[0] for result in group)
            wanted = any(user_flags(result)[1] for result in group)
            year = picked.get("year") or "????"
            title = display_title(picked, artist_name)
            fmt = format_label(picked)
            link = release_link(picked)

            if owned:
                out(f"  = {year}  {title}  [in collection]")
                existing += 1
                continue
            if remaining is not None and remaining <= 0:
                stopped = True
                break

            if args.dry_run:
                out(f"  + {year}  {title}  ({fmt})  {link}")
                added += 1
                if cfg.wantlist:
                    if wanted:
                        wanted_existing += 1
                    else:
                        wanted_added += 1
            else:
                status, _ = client.add_to_collection(int(picked["id"]), folder)
                if status == 409:
                    out(f"  = {year}  {title}  [already in collection]")
                    existing += 1
                    continue
                out(f"  + {year}  {title}  ({fmt})  {link}")
                added += 1
                if cfg.wantlist:
                    if wanted:
                        wanted_existing += 1
                    else:
                        want_status, _ = client.add_to_wantlist(int(picked["id"]))
                        if want_status == 409:
                            wanted_existing += 1
                        else:
                            wanted_added += 1

            if remaining is not None:
                remaining -= 1
        if stopped:
            break

    if args.dry_run:
        out(f"\nDry run: would add {added} release(s) to collection folder {folder}.")
    else:
        out(
            f"\nAdded {added} release(s) to collection folder {folder}; "
            f"{existing} already there."
        )
    if cfg.wantlist:
        out(f"Wantlist: {wanted_added} added, {wanted_existing} already listed.")
    if stopped:
        out(f"Stopped at --limit {args.limit}.")
    return 1 if failures else 0


def cmd_find_artist(cfg: Config, query: str, *, verbose: bool = False) -> int:
    client = make_client(cfg, verbose=verbose, need_username=False)
    results = client.find_artists(query)
    if not results:
        print(f"No artist found for {query!r}.")
        return 0
    for result in results[:20]:
        print(
            f'{result.get("id"):>9}  {result.get("title")}  '
            f'{WEB_BASE}/artist/{result.get("id")}'
        )
    return 0


def cmd_list_folders(cfg: Config, *, verbose: bool = False) -> int:
    client = make_client(cfg, verbose=verbose)
    folders = client.folders()
    print(f'{"ID":>4}  {"Name":<30}  Count')
    for entry in folders:
        print(
            f'{entry.get("id"):>4}  {str(entry.get("name", "")):<30}  '
            f'{entry.get("count", "")}'
        )
    print("\nFolder 0 ('All') is read-only; use folder 1 or a custom folder.")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="lp.py",
        description=(
            "Add Vinyl LP releases by chosen artists to a Discogs collection "
            "folder (and optionally the wantlist)."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="TOML config file (default: ./config.toml, then next to lp.py)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="read DISCOGS_* variables from this file (default: ./.env, then next to lp.py)",
    )
    parser.add_argument("--username", help="Discogs username (default: token identity)")
    parser.add_argument(
        "--folder",
        help="collection folder id or name (default: from config, usually 1)",
    )
    wantlist = parser.add_mutually_exclusive_group()
    wantlist.add_argument(
        "--wantlist",
        dest="wantlist",
        action="store_true",
        default=None,
        help="also add each new release to the wantlist",
    )
    wantlist.add_argument(
        "--no-wantlist",
        dest="wantlist",
        action="store_false",
        default=None,
        help="do not touch the wantlist",
    )
    album = parser.add_mutually_exclusive_group()
    album.add_argument(
        "--one-per-album",
        dest="one_per_album",
        action="store_true",
        default=None,
        help="add one pressing per album (master release)",
    )
    album.add_argument(
        "--all-pressings",
        dest="one_per_album",
        action="store_false",
        default=None,
        help="add every matching Vinyl LP pressing",
    )
    parser.add_argument(
        "--include-unofficial",
        action="store_true",
        default=None,
        help="include unofficial/bootleg releases",
    )
    parser.add_argument(
        "--pick",
        choices=PICK_MODES,
        default=None,
        help="when one-per-album: most_owned (availability) or earliest",
    )
    parser.add_argument(
        "--max-per-artist",
        type=int,
        default=None,
        help="cap albums per artist (0 = no cap)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="stop after adding this many new releases (0 = no limit)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be added without changing anything",
    )
    parser.add_argument(
        "--list-folders",
        action="store_true",
        help="list collection folders and exit",
    )
    parser.add_argument(
        "--find-artist",
        metavar="NAME",
        help="search Discogs artists and print ids, then exit",
    )
    parser.add_argument("--verbose", action="store_true", help="log API requests")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        env_path = locate_env_file(args.env_file)
        if env_path is not None:
            apply_env_file(env_path)
            if args.verbose:
                print(f"lp: loaded environment from {env_path}", file=sys.stderr)

        path = locate_config(args.config)
        cfg = load_config(path) if path is not None else Config()
        if path is None:
            cfg.username = os.environ.get("DISCOGS_USERNAME")
            cfg.token = os.environ.get("DISCOGS_TOKEN")

        if args.username:
            cfg.username = args.username
        if args.folder is not None:
            cfg.folder = args.folder
        if args.wantlist is not None:
            cfg.wantlist = args.wantlist
        if args.one_per_album is not None:
            cfg.one_per_album = args.one_per_album
        if args.include_unofficial is not None:
            cfg.include_unofficial = args.include_unofficial
        if args.pick is not None:
            cfg.pick = args.pick
        if args.max_per_artist is not None:
            cfg.max_per_artist = args.max_per_artist

        if args.find_artist:
            return cmd_find_artist(cfg, args.find_artist, verbose=args.verbose)
        if args.list_folders:
            return cmd_list_folders(cfg, verbose=args.verbose)
        return sync(cfg, args)
    except (ConfigError, DiscogsError) as exc:
        print(f"lp: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nlp: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
