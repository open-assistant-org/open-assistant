"""Tests for SharePoint support in the Outlook/Graph integration."""

import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from src.core.tools.metadata import get_tool_service  # noqa: F401  (import check)
from src.integrations.outlook.auth import DEFAULT_SCOPES, SITE_SEARCH_SCOPES
from src.integrations.outlook.client import OutlookClient

MIGRATION = Path(__file__).resolve().parents[1] / "src/core/migrations/065_sharepoint_tools.sql"


def _resp(json_data=None, content=b"", status=200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = json_data or {}
    r.content = content
    r.headers = {}
    r.raise_for_status.return_value = None
    return r


@pytest.fixture
def client():
    return OutlookClient("tok")


class TestDriveBase:
    @patch("src.integrations.outlook.client.requests.get")
    def test_default_is_onedrive(self, get, client):
        get.return_value = _resp({"value": []})
        client.list_files("/")
        assert get.call_args[0][0].endswith("/me/drive/root/children")

    @patch("src.integrations.outlook.client.requests.get")
    def test_drive_id_targets_library(self, get, client):
        get.return_value = _resp({"value": []})
        client.list_files("/Reports/2026", drive_id="b!abc")
        url = get.call_args[0][0]
        assert "/drives/b%21abc/root:/Reports/2026:/children" in url
        assert "/me/drive" not in url

    @patch("src.integrations.outlook.client.requests.get")
    def test_list_files_follows_paging(self, get, client):
        get.side_effect = [
            _resp({"value": [{"id": "1"}], "@odata.nextLink": "https://next"}),
            _resp({"value": [{"id": "2"}]}),
        ]
        assert [f["id"] for f in client.list_files()] == ["1", "2"]

    @patch("src.integrations.outlook.client.requests.get")
    def test_read_file_by_id_in_library(self, get, client):
        get.return_value = _resp(content=b"data")
        assert client.read_file("item1", drive_id="d1") == b"data"
        assert get.call_args[0][0].endswith("/drives/d1/items/item1/content")

    @patch("src.integrations.outlook.client.requests.get")
    def test_search_escapes_quotes(self, get, client):
        get.return_value = _resp({"value": []})
        client.search_files("o'brien", drive_id="d1")
        assert "search(q='o%27%27brien')" in get.call_args[0][0]


class TestSharePointDiscovery:
    @patch("src.integrations.outlook.client.requests.get")
    def test_search_sites(self, get, client):
        get.return_value = _resp({"value": [{"id": "s1"}]})
        assert client.search_sites("marketing") == [{"id": "s1"}]
        assert get.call_args[1]["params"]["search"] == "marketing"

    @patch("src.integrations.outlook.client.requests.get")
    def test_list_site_drives(self, get, client):
        get.return_value = _resp({"value": [{"id": "d1"}]})
        client.list_site_drives("host,guid,guid")
        assert "/sites/host%2Cguid%2Cguid/drives" in get.call_args[0][0]


class TestWrites:
    @patch("src.integrations.outlook.client.requests.put")
    def test_small_upload_uses_simple_put(self, put, client):
        put.return_value = _resp({"id": "n"})
        client.upload_file("/Docs", "a.txt", content=b"hi", drive_id="d1")
        assert put.call_args[0][0].endswith("/drives/d1/root:/Docs/a.txt:/content")

    @patch("src.integrations.outlook.client.requests.put")
    @patch("src.integrations.outlook.client.requests.post")
    def test_large_upload_uses_session(self, post, put, client):
        post.return_value = _resp({"uploadUrl": "https://upload/x"})
        put.return_value = _resp({"id": "big"}, status=201)
        client.UPLOAD_CHUNK_BYTES = 4 * 1024 * 1024
        data = b"x" * (client.SIMPLE_UPLOAD_MAX_BYTES + 1)
        result = client.upload_file("/", "big.bin", content=data, drive_id="d1")
        assert post.call_args[0][0].endswith("/drives/d1/root:/big.bin:/createUploadSession")
        assert result == {"id": "big"}
        assert put.call_count == 2
        for call in put.call_args_list:
            assert "Authorization" not in call[1]["headers"]
        assert put.call_args[1]["headers"]["Content-Range"].endswith(f"/{len(data)}")

    @patch("src.integrations.outlook.client.time.sleep")
    @patch("src.integrations.outlook.client.requests.put")
    @patch("src.integrations.outlook.client.requests.post")
    def test_chunk_retries_transient_failure(self, post, put, _sleep, client):
        post.return_value = _resp({"uploadUrl": "https://upload/x"})
        bad = _resp(status=503)
        bad.raise_for_status.side_effect = requests.HTTPError(response=bad)
        put.side_effect = [bad, requests.ConnectionError("boom"), _resp({"id": "big"}, status=201)]
        data = b"x" * (client.SIMPLE_UPLOAD_MAX_BYTES + 1)
        client.UPLOAD_CHUNK_BYTES = len(data)
        assert client.upload_file("/", "big.bin", content=data, drive_id="d1") == {"id": "big"}
        assert put.call_count == 3

    @patch("src.integrations.outlook.client.requests.delete")
    @patch("src.integrations.outlook.client.time.sleep")
    @patch("src.integrations.outlook.client.requests.put")
    @patch("src.integrations.outlook.client.requests.post")
    def test_failed_upload_cancels_session(self, post, put, _sleep, delete, client):
        post.return_value = _resp({"uploadUrl": "https://upload/x"})
        bad = _resp(status=500)
        bad.raise_for_status.side_effect = requests.HTTPError(response=bad)
        put.return_value = bad
        data = b"x" * (client.SIMPLE_UPLOAD_MAX_BYTES + 1)
        with pytest.raises(requests.HTTPError):
            client.upload_file("/", "big.bin", content=data, drive_id="d1")
        assert put.call_count == 4  # initial try + 3 retries
        delete.assert_called_once_with("https://upload/x")

    @patch("src.integrations.outlook.client.requests.post")
    def test_create_folder(self, post, client):
        post.return_value = _resp({"id": "f"})
        client.create_folder("/Docs", "New", drive_id="d1")
        assert post.call_args[0][0].endswith("/drives/d1/root:/Docs:/children")
        assert post.call_args[1]["json"]["name"] == "New"

    @patch("src.integrations.outlook.client.requests.delete")
    def test_delete_item(self, delete, client):
        delete.return_value = _resp(status=204)
        assert client.delete_item("i1", drive_id="d1") is True
        assert delete.call_args[0][0].endswith("/drives/d1/items/i1")

    @patch("src.integrations.outlook.client.requests.patch")
    def test_move_item(self, patch_, client):
        patch_.return_value = _resp({"id": "i1"})
        client.move_item("i1", new_folder_id="f2", new_name="b.txt", drive_id="d1")
        assert patch_.call_args[1]["json"] == {"parentReference": {"id": "f2"}, "name": "b.txt"}

    def test_move_requires_target(self, client):
        with pytest.raises(ValueError):
            client.move_item("i1")


def test_service_search_sites_falls_back_to_name():
    from src.services.outlook import OutlookService

    svc = OutlookService.__new__(OutlookService)
    fake = MagicMock()
    fake.search_sites.return_value = [
        {"id": "1", "name": "mkt", "displayName": "Marketing"},
        {"id": "2", "name": "grp-site", "webUrl": "https://x/sites/grp"},
        {"id": "3", "webUrl": "https://x/sites/z"},
    ]
    svc._get_client = lambda scopes=None: fake
    labels = [s["displayName"] for s in svc.search_sites("q")]
    assert labels == ["Marketing", "grp-site", "https://x/sites/z"]


def test_sites_scope_only_requested_for_site_search():
    # Default scopes must stay unchanged so existing sign-ins keep working.
    assert "Sites.Read.All" not in DEFAULT_SCOPES
    assert "Files.ReadWrite.All" in DEFAULT_SCOPES
    assert set(SITE_SEARCH_SCOPES) == set(DEFAULT_SCOPES) | {"Sites.Read.All"}


def test_only_site_search_requests_extra_scope():
    from src.services.outlook import OutlookService

    svc = OutlookService.__new__(OutlookService)
    fake = MagicMock()
    fake.search_sites.return_value = []
    svc._get_client = MagicMock(return_value=fake)
    svc.search_sites("q")
    svc._get_client.assert_called_once_with(scopes=SITE_SEARCH_SCOPES)

    svc._get_client.reset_mock()
    fake.list_site_drives.return_value = []
    svc.list_site_libraries("site")
    svc._get_client.assert_called_once_with()


def test_tools_registered_and_routed():
    from src.core.tools.definitions import define_outlook_tools

    define_outlook_tools()
    from src.core.tools.registry import get_tool_registry

    names = [
        "sharepoint_search_sites",
        "sharepoint_list_libraries",
        "sharepoint_list_files",
        "sharepoint_search_files",
        "sharepoint_read_file",
        "sharepoint_upload_file",
        "sharepoint_create_folder",
        "sharepoint_move_file",
        "sharepoint_delete_file",
    ]
    for n in names:
        assert get_tool_service(n) == "outlook"
    registry = get_tool_registry()
    for n in names:
        assert registry.get(n) is not None, n


def test_migration_adds_tools_idempotently():
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE schema_migrations (version TEXT PRIMARY KEY);
        CREATE TABLE agent_definitions (
            name TEXT, tools TEXT, intent_keywords TEXT, updated_at TEXT);
        INSERT INTO agent_definitions VALUES
          ('file_handler', '["outlook_read_file"]', '["file"]', NULL),
          ('research', '["web_search"]', '[]', NULL);
        """)
    sql = MIGRATION.read_text()
    conn.executescript(sql)
    conn.executescript(sql)  # second run is a no-op
    fh = json.loads(
        conn.execute("SELECT tools FROM agent_definitions WHERE name='file_handler'").fetchone()[0]
    )
    rs = json.loads(
        conn.execute("SELECT tools FROM agent_definitions WHERE name='research'").fetchone()[0]
    )
    kw = json.loads(
        conn.execute(
            "SELECT intent_keywords FROM agent_definitions WHERE name='file_handler'"
        ).fetchone()[0]
    )
    assert fh[0] == "outlook_read_file" and len(fh) == len(set(fh)) == 10
    assert "sharepoint_delete_file" in fh and "sharepoint_delete_file" not in rs
    assert "sharepoint_read_file" in rs and len(rs) == 6
    assert "sharepoint" in kw
