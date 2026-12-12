import argparse
import json
import os
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import lp


def make_release(
    release_id: int,
    *,
    master_id: int = 0,
    year: str = "1970",
    title: str | None = None,
    formats=None,
    have: int = 0,
    in_collection: bool = False,
    in_wantlist: bool = False,
    country: str = "Brazil",
):
    return {
        "id": release_id,
        "type": "release",
        "master_id": master_id,
        "title": title or f"Tim Maia - Album {release_id}",
        "year": year,
        "format": formats if formats is not None else ["Vinyl", "LP", "Album"],
        "community": {"have": have, "want": 0},
        "user_data": {
            "in_collection": in_collection,
            "in_wantlist": in_wantlist,
        },
        "country": country,
        "uri": f"/Tim-Maia-Album-{release_id}/release/{release_id}",
    }


def sample_releases():
    return [
        make_release(101, master_id=500, year="1970", have=10),
        make_release(102, master_id=500, year="2015", have=200),
        make_release(103, year="1972", have=5),
        make_release(104, master_id=501, formats=["Vinyl", '12"']),
        make_release(105, master_id=502, formats=["CD", "Album"]),
        make_release(
            106, master_id=503, formats=["Vinyl", "LP", "Unofficial Release"]
        ),
        make_release(107, master_id=504, country="US"),
        make_release(108, formats="Vinyl, LP, Album", year="1974", have=3),
        make_release(109, master_id=505, in_collection=True),
    ]


class FakeApi:
    def __init__(self, handlers=None, fallback=None):
        self.handlers = handlers or {}
        self.fallback = fallback
        self.calls = []
        self.now = 0.0
        self.sleeps = []

    def transport(self, method, url, headers, data):
        parsed = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        body = json.loads(data) if data else None
        self.calls.append((method, parsed.path, query, body, headers))

        handler = self.handlers.get((method, parsed.path))
        if handler is not None:
            result = handler(query, body, headers, self)
        elif self.fallback is not None:
            result = self.fallback(method, parsed.path, query, body, headers, self)
        else:
            return 404, {}, json.dumps({"message": "not found"}).encode()

        if len(result) == 3:
            status, response_headers, payload = result
        else:
            status, payload = result
            response_headers = {}
        raw = (
            payload
            if isinstance(payload, bytes)
            else json.dumps(payload).encode("utf-8")
        )
        return status, response_headers, raw

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def clock(self):
        return self.now

    def client(self, *, username="tester", token="secret", min_interval=0.0):
        return lp.Discogs(
            username,
            token,
            transport=self.transport,
            sleep=self.sleep,
            clock=self.clock,
            min_interval=min_interval,
        )


def search_handler(releases):
    def handler(query, body, headers, api):
        if query.get("type") == "artist":
            return 200, {
                "results": [
                    {
                        "type": "artist",
                        "id": 42,
                        "title": "Tim Maia",
                        "uri": "/artist/Tim-Maia",
                    }
                ]
            }
        return 200, {
            "results": list(releases),
            "pagination": {"page": 1, "pages": 1, "items": len(releases)},
        }

    return handler


class BuildGroupsTests(unittest.TestCase):
    def test_filters_formats_unofficial_and_country(self):
        cfg = lp.Config(countries=("Brazil",))
        groups, skipped = lp.build_groups(sample_releases(), cfg)

        self.assertEqual(
            set(groups),
            {
                ("master", 500),
                ("release", 103),
                ("release", 108),
                ("master", 505),
            },
        )
        self.assertEqual(skipped["not_lp"], 2)
        self.assertEqual(skipped["unofficial"], 1)
        self.assertEqual(skipped["country"], 1)
        self.assertEqual([r["id"] for r in groups[("master", 500)]], [101, 102])
        self.assertEqual("Vinyl, LP, Album", groups[("release", 108)][0]["format"])

    def test_all_pressings_uses_release_keys(self):
        cfg = lp.Config(one_per_album=False)
        groups, _ = lp.build_groups(sample_releases(), cfg)

        self.assertIn(("release", 101), groups)
        self.assertIn(("release", 102), groups)
        self.assertNotIn(("master", 500), groups)

    def test_choose_most_owned_and_earliest(self):
        group = [
            make_release(101, master_id=500, year="1970", have=10),
            make_release(102, master_id=500, year="2015", have=200),
        ]
        self.assertEqual(102, lp.choose_release(group, "most_owned")["id"])
        self.assertEqual(101, lp.choose_release(group, "earliest")["id"])

    def test_string_format_is_labelled_intact(self):
        result = make_release(1, formats="Vinyl, LP, Album")
        self.assertEqual("Vinyl, LP, Album", lp.format_label(result))


class ConfigTests(unittest.TestCase):
    def test_load_config_and_env_token(self):
        text = """
username = "alice"
folder = "LP buying list"
wantlist = true
one_per_album = false
pick = "earliest"
include_unofficial = true
countries = ["Brazil", "US"]
max_per_artist = 5
artists = ["Tim Maia", { name = "Cartola", id = 123 }]
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(text, encoding="utf-8")
            with mock.patch.dict(
                os.environ, {"DISCOGS_TOKEN": "env-token"}, clear=True
            ):
                cfg = lp.load_config(path)

        self.assertEqual("alice", cfg.username)
        self.assertEqual("env-token", cfg.token)
        self.assertEqual("LP buying list", cfg.folder)
        self.assertTrue(cfg.wantlist)
        self.assertFalse(cfg.one_per_album)
        self.assertEqual("earliest", cfg.pick)
        self.assertTrue(cfg.include_unofficial)
        self.assertEqual(("Brazil", "US"), cfg.countries)
        self.assertEqual(5, cfg.max_per_artist)
        self.assertEqual(2, len(cfg.artists))
        self.assertEqual("Tim Maia", cfg.artists[0].name)
        self.assertEqual(123, cfg.artists[1].discogs_id)

    def test_rejects_bad_pick(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text('pick = "cheapest"\nartists = []\n', encoding="utf-8")
            with self.assertRaises(lp.ConfigError):
                lp.load_config(path)

    def test_rejects_token_in_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text('token = "secret"\nartists = []\n', encoding="utf-8")
            with self.assertRaises(lp.ConfigError) as ctx:
                lp.load_config(path)
        self.assertIn("DISCOGS_TOKEN", str(ctx.exception))


class EnvFileTests(unittest.TestCase):
    def write_env(self, directory: str, text: str) -> Path:
        path = Path(directory) / ".env"
        path.write_text(text, encoding="utf-8")
        return path

    def test_parse_env_file_supports_export_quotes_and_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_env(
                tmp,
                "# comment\n"
                'export DISCOGS_TOKEN="tok\\nvalue"  # token\n'
                "DISCOGS_USERNAME = 'someone'\n"
                "LP_CONFIG=/tmp/custom config.toml\n"
                "LP_UNQUOTED=hello # inline comment\n",
            )
            values = lp.parse_env_file(path)

        self.assertEqual("tok\nvalue", values["DISCOGS_TOKEN"])
        self.assertEqual("someone", values["DISCOGS_USERNAME"])
        self.assertEqual("/tmp/custom config.toml", values["LP_CONFIG"])
        self.assertEqual("hello", values["LP_UNQUOTED"])

    def test_apply_env_file_does_not_override_existing_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_env(
                tmp,
                "DISCOGS_TOKEN=from-file\n"
                "DISCOGS_USERNAME=from-file\n"
                "LP_CONFIG=/tmp/lp.toml\n"
                "OTHER=ignored\n",
            )
            with mock.patch.dict(
                os.environ, {"DISCOGS_USERNAME": "already-set"}, clear=True
            ):
                lp.apply_env_file(path)
                self.assertEqual("from-file", os.environ["DISCOGS_TOKEN"])
                self.assertEqual("already-set", os.environ["DISCOGS_USERNAME"])
                self.assertEqual("/tmp/lp.toml", os.environ["LP_CONFIG"])
                self.assertNotIn("OTHER", os.environ)

    def test_parse_env_file_rejects_bad_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_env(tmp, "NOT A KEY\n")
            with self.assertRaises(lp.ConfigError):
                lp.parse_env_file(path)

    def test_locate_env_file_rejects_missing_explicit_path(self):
        with self.assertRaises(lp.ConfigError):
            lp.locate_env_file(Path("/definitely/not/a/real/.env"))

    def test_main_loads_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_env(tmp, "DISCOGS_TOKEN=from-env\n")
            with mock.patch.dict(os.environ, {}, clear=True):
                with mock.patch.object(lp, "cmd_find_artist", return_value=0) as cmd:
                    code = lp.main(
                        ["--env-file", str(path), "--find-artist", "Tim Maia"]
                    )
                    self.assertEqual(0, code)
                    cmd.assert_called_once()
                    self.assertEqual("from-env", cmd.call_args.args[0].token)
                    self.assertEqual("from-env", os.environ["DISCOGS_TOKEN"])


class ArgTests(unittest.TestCase):
    def test_boolean_overrides_are_none_without_flags(self):
        args = lp.parse_args([])
        self.assertIsNone(args.wantlist)
        self.assertIsNone(args.one_per_album)
        self.assertIsNone(args.include_unofficial)

    def test_boolean_flags_set_expected_values(self):
        self.assertTrue(lp.parse_args(["--wantlist"]).wantlist)
        self.assertFalse(lp.parse_args(["--no-wantlist"]).wantlist)
        self.assertTrue(lp.parse_args(["--one-per-album"]).one_per_album)
        self.assertFalse(lp.parse_args(["--all-pressings"]).one_per_album)
        self.assertTrue(lp.parse_args(["--include-unofficial"]).include_unofficial)


class ClientTests(unittest.TestCase):
    def test_search_uses_artist_filter_and_paginates(self):
        def handler(query, body, headers, api):
            self.assertEqual("Tim Maia", query["artist"])
            self.assertEqual("release", query["type"])
            self.assertEqual("Vinyl", query["format"])
            self.assertEqual("100", query["per_page"])
            page = int(query["page"])
            release_id = 300 + page
            return 200, {
                "results": [make_release(release_id, formats=["Vinyl", "LP"])],
                "pagination": {"page": page, "pages": 2},
            }

        api = FakeApi({("GET", "/database/search"): handler})
        results = list(api.client().search_releases("Tim Maia"))

        self.assertEqual([301, 302], [result["id"] for result in results])
        self.assertEqual(2, len(api.calls))

    def test_throttles_between_requests(self):
        api = FakeApi(
            {
                ("GET", "/database/search"): lambda q, b, h, a: (200, {"results": []}),
            }
        )
        client = api.client(min_interval=1.0)
        client.find_artists("one")
        client.find_artists("two")

        self.assertEqual(1, len(api.sleeps))
        self.assertAlmostEqual(1.0, api.sleeps[0])
        self.assertGreaterEqual(api.now, 1.0)

    def test_retries_429_after_retry_after(self):
        attempts = []

        def handler(query, body, headers, api):
            attempts.append(1)
            if len(attempts) == 1:
                return (
                    429,
                    {"retry-after": "2"},
                    b'{"message": "slow down"}',
                )
            return 200, {"results": []}

        api = FakeApi({("GET", "/database/search"): handler})
        result = api.client().find_artists("x")

        self.assertEqual([], result)
        self.assertEqual(2, len(attempts))
        self.assertIn(2.0, api.sleeps)

    def test_401_raises(self):
        api = FakeApi(
            {
                ("GET", "/database/search"): lambda q, b, h, a: (
                    401,
                    {"message": "You must authenticate"},
                ),
            }
        )
        with self.assertRaises(lp.DiscogsError) as ctx:
            api.client().find_artists("x")
        self.assertIn("401", str(ctx.exception))

    def test_add_collection_tolerates_409(self):
        api = FakeApi(
            {
                (
                    "POST",
                    "/users/tester/collection/folders/1/releases/55",
                ): lambda q, b, h, a: (409, {"message": "already there"}),
            }
        )
        status, _ = api.client().add_to_collection(55, 1)
        self.assertEqual(409, status)

    def test_resolve_artist_exact_and_explicit(self):
        def handler(query, body, headers, api):
            return 200, {
                "results": [
                    {"type": "artist", "id": 1, "title": "Tim Maia"},
                    {"type": "artist", "id": 2, "title": "Tim Maia (2)"},
                ]
            }

        api = FakeApi(
            {
                ("GET", "/database/search"): handler,
                ("GET", "/artists/123"): lambda q, b, h, a: (
                    200,
                    {"name": "Cartola"},
                ),
            }
        )
        client = api.client()
        self.assertEqual((1, "Tim Maia"), client.resolve_artist(lp.Artist("Tim Maia")))
        self.assertEqual(
            (123, "Cartola"), client.resolve_artist(lp.Artist(discogs_id=123))
        )

    def test_resolve_artist_ambiguous_raises(self):
        def handler(query, body, headers, api):
            return 200, {
                "results": [
                    {"type": "artist", "id": 1, "title": "Some Artist (2)"},
                    {"type": "artist", "id": 2, "title": "Some Artist (3)"},
                ]
            }

        api = FakeApi({("GET", "/database/search"): handler})
        with self.assertRaises(lp.ConfigError) as ctx:
            api.client().resolve_artist(lp.Artist("Some Artist"))
        self.assertIn("1: Some Artist (2)", str(ctx.exception))
        self.assertIn("explicit id", str(ctx.exception))

    def test_resolve_folder_by_name_and_readonly_guard(self):
        api = FakeApi(
            {
                ("GET", "/users/tester/collection/folders"): lambda q, b, h, a: (
                    200,
                    {
                        "folders": [
                            {"id": 0, "name": "All", "count": 2},
                            {"id": 7, "name": "LP buy list", "count": 1},
                        ]
                    },
                ),
            }
        )
        client = api.client()
        self.assertEqual(7, lp.resolve_folder(client, "LP buy list"))
        self.assertEqual(7, lp.resolve_folder(client, "7"))
        with self.assertRaises(lp.ConfigError):
            lp.resolve_folder(client, 0)


class SyncTests(unittest.TestCase):
    def cfg(self):
        return lp.Config(
            username="tester",
            token="secret",
            folder=1,
            wantlist=True,
            countries=("Brazil",),
            artists=[lp.Artist("Tim Maia")],
        )

    def args(self, *, dry_run):
        return argparse.Namespace(limit=0, dry_run=dry_run, verbose=False)

    def test_dry_run_shows_planned_additions_without_writes(self):
        api = FakeApi(
            {("GET", "/database/search"): search_handler(sample_releases())}
        )
        lines = []
        code = lp.sync(
            self.cfg(),
            self.args(dry_run=True),
            client=api.client(),
            out=lines.append,
        )

        self.assertEqual(0, code)
        text = "\n".join(lines)
        self.assertIn("would add 3 release(s)", text)
        self.assertIn("+ 2015  Album 102", text)
        self.assertIn("+ 1972  Album 103", text)
        self.assertIn("+ 1974  Album 108", text)
        self.assertIn("= 1970  Album 109  [in collection]", text)
        self.assertIn("Wantlist: 3 added", text)
        self.assertFalse(
            [call for call in api.calls if call[0] in {"POST", "PUT"}]
        )

    def test_adds_collection_and_wantlist(self):
        def fallback(method, path, query, body, headers, api):
            if method == "POST" and path.startswith(
                "/users/tester/collection/folders/1/releases/"
            ):
                return 201, {"instance_id": 1}
            if method == "PUT" and path.startswith("/users/tester/wants/"):
                return 201, {}
            return 404, {"message": "not found"}

        api = FakeApi(
            {("GET", "/database/search"): search_handler(sample_releases())},
            fallback=fallback,
        )
        lines = []
        code = lp.sync(
            self.cfg(),
            self.args(dry_run=False),
            client=api.client(),
            out=lines.append,
        )

        self.assertEqual(0, code)
        added_paths = [
            path
            for method, path, *_ in api.calls
            if method == "POST"
        ]
        want_paths = [
            path for method, path, *_ in api.calls if method == "PUT"
        ]
        self.assertEqual(
            [
                "/users/tester/collection/folders/1/releases/102",
                "/users/tester/collection/folders/1/releases/103",
                "/users/tester/collection/folders/1/releases/108",
            ],
            added_paths,
        )
        self.assertEqual(
            [
                "/users/tester/wants/102",
                "/users/tester/wants/103",
                "/users/tester/wants/108",
            ],
            want_paths,
        )
        text = "\n".join(lines)
        self.assertIn("Added 3 release(s)", text)
        self.assertIn("Wantlist: 3 added", text)

    def test_409_is_counted_and_skips_wantlist(self):
        def fallback(method, path, query, body, headers, api):
            if method == "POST":
                return 409, {"message": "already in collection"}
            if method == "PUT":
                return 201, {}
            return 404, {"message": "not found"}

        api = FakeApi(
            {
                ("GET", "/database/search"): search_handler(
                    [make_release(101, formats=["Vinyl", "LP"])]
                )
            },
            fallback=fallback,
        )
        lines = []
        code = lp.sync(
            self.cfg(),
            self.args(dry_run=False),
            client=api.client(),
            out=lines.append,
        )

        self.assertEqual(0, code)
        text = "\n".join(lines)
        self.assertIn("[already in collection]", text)
        self.assertIn("Added 0 release(s)", text)
        self.assertFalse([call for call in api.calls if call[0] == "PUT"])

    def test_limit_stops_new_additions(self):
        api = FakeApi(
            {("GET", "/database/search"): search_handler(sample_releases())}
        )
        args = self.args(dry_run=True)
        args.limit = 2
        lines = []
        code = lp.sync(self.cfg(), args, client=api.client(), out=lines.append)

        self.assertEqual(0, code)
        text = "\n".join(lines)
        self.assertIn("would add 2 release(s)", text)
        self.assertIn("Stopped at --limit 2.", text)

    def test_all_pressings_adds_both_master_versions(self):
        api = FakeApi(
            {
                ("GET", "/database/search"): search_handler(
                    [
                        make_release(101, master_id=500, year="1970"),
                        make_release(102, master_id=500, year="2015"),
                    ]
                )
            }
        )
        cfg = self.cfg()
        cfg.one_per_album = False
        lines = []
        lp.sync(cfg, self.args(dry_run=True), client=api.client(), out=lines.append)

        text = "\n".join(lines)
        self.assertIn("would add 2 release(s)", text)
        self.assertIn("Album 101", text)
        self.assertIn("Album 102", text)


if __name__ == "__main__":
    unittest.main()
