"""
These tests run against a local stand-in for the Gofile API, they need no account and no network.
The stand-in follows the documented behaviour: listing a folder is Premium only, everything else works on any account.
"""

import hashlib
import re
from copy import deepcopy

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.gofile_uploader import api as api_module
from src.gofile_uploader.conftest import BASE_CONFIG
from src.gofile_uploader.gofile_uploader import GofileIOUploader

pytestmark = pytest.mark.asyncio(scope="session")


class FakeGofile:
    def __init__(self, tier="guest"):
        self.tier = tier
        self.uploads = []
        self.updates = []
        self.folders = []
        self.listings = 0
        self.failures_left = 0
        self.app = web.Application()
        self.app.router.add_get("/accounts/getid", self.get_id)
        self.app.router.add_get("/accounts/{id}", self.get_account)
        self.app.router.add_get("/contents/{id}", self.get_content)
        self.app.router.add_put("/contents/{id}/update", self.update)
        self.app.router.add_post("/contents/createfolder", self.create_folder)
        self.app.router.add_post("/contents/uploadfile", self.upload)

    @staticmethod
    def ok(data):
        return web.json_response({"status": "ok", "data": data})

    async def get_id(self, request):
        return self.ok({"id": "account"})

    async def get_account(self, request):
        return self.ok({"id": "account", "tier": self.tier, "rootFolder": "root"})

    async def get_content(self, request):
        self.listings += 1
        if self.tier != "premium":
            return web.json_response({"status": "error-notPremium", "data": {}}, status=401)
        children = {x["id"]: x for x in self.uploads + self.folders if x["parentFolder"] == request.match_info["id"]}
        return self.ok({"name": "root", "id": request.match_info["id"], "public": False, "children": children})

    async def update(self, request):
        data = await request.post()
        self.updates.append((request.match_info["id"], data["attribute"], data["attributeValue"]))
        return self.ok({})

    async def create_folder(self, request):
        data = await request.post()
        folder = {
            "id": f"folder{len(self.folders)}",
            "type": "folder",
            "name": data["folderName"],
            "parentFolder": data["parentFolderId"],
        }
        self.folders.append(folder)
        return self.ok(folder)

    async def upload(self, request):
        body = await request.read()
        if self.failures_left:
            self.failures_left -= 1
            return web.Response(status=500)
        # Keep the file name exactly as sent instead of letting a multipart parser decode it
        name = re.search(rb'filename="(.*?)"\r\n', body).group(1).decode("utf-8")
        boundary = body.split(b"\r\n", 1)[0]
        parts = [x.split(b"\r\n\r\n", 1) for x in body.split(boundary)[1:-1]]
        content = next(x[1][:-2] for x in parts if b'name="file"' in x[0])
        parent = next(x[1][:-2].decode() for x in parts if b'name="folderId"' in x[0])
        file = {
            "id": f"file{len(self.uploads)}",
            "type": "file",
            "name": name,
            "parentFolder": parent,
            "md5": hashlib.md5(content).hexdigest(),
        }
        self.uploads.append(file)
        return self.ok(file)


@pytest_asyncio.fixture(loop_scope="session")
async def make_client(monkeypatch):
    servers, clients = [], []
    real_session = aiohttp.ClientSession

    async def make(tier="guest", gofile=None, history=None, **options):
        gofile = gofile or FakeGofile(tier)
        server = TestServer(gofile.app)
        await server.start_server()
        servers.append(server)
        monkeypatch.setattr(
            api_module.aiohttp,
            "ClientSession",
            lambda base_url=None, **kwargs: real_session(server.make_url("/"), **kwargs),
        )
        config = {**deepcopy(BASE_CONFIG), "token": "123", **options}
        if history:
            config["history"] = history
        client = GofileIOUploader(config)
        clients.append(client)
        await client.api.init()
        return client, gofile

    yield make
    for client in clients:
        await client.cleanup_api_sessions()
    for server in servers:
        await server.close()


@pytest.fixture
def no_sleep(monkeypatch):
    async def sleep(_):
        pass

    monkeypatch.setattr(api_module.asyncio, "sleep", sleep)


@pytest.mark.parametrize("name", ["plain.txt", "with space (1).txt", "美」.txt", "日本語 ファイル.txt", "é%20+&.txt"])
async def test_file_name_is_sent_unchanged(make_client, tmp_path, name):
    client, gofile = await make_client()
    file = tmp_path / name
    file.write_text("hello")

    await client.upload_files(file)

    assert [x["name"] for x in gofile.uploads] == [name]
    assert gofile.updates == []


async def test_free_account_does_not_list_folders(make_client, tmp_path):
    client, gofile = await make_client()
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "b.txt").write_text("b")

    await client.upload_files(tmp_path, "my folder")

    assert gofile.listings == 0
    assert sorted(x["name"] for x in gofile.uploads) == ["a.txt", "b.txt"]
    assert {x["parentFolder"] for x in gofile.uploads} == {"folder0"}


async def test_free_account_uses_history(make_client, tmp_path):
    client, gofile = await make_client()
    file = tmp_path / "a.txt"
    file.write_text("a")
    await client.upload_files(file, "my folder")

    renamed = file.rename(tmp_path / "renamed.txt")
    for _ in range(2):
        client, _ = await make_client(gofile=FakeGofileView(gofile), history=client.options["history"])
        await client.upload_files(renamed, "my folder")

    assert len(gofile.folders) == 1
    assert len(gofile.uploads) == 1
    assert gofile.updates == [("file0", "name", "renamed.txt")]


class FakeGofileView(FakeGofile):
    """Same remote state as another FakeGofile but with an app of its own, an app can only be served once"""

    def __init__(self, other):
        super().__init__(other.tier)
        self.uploads, self.updates, self.folders = other.uploads, other.updates, other.folders


async def test_free_account_public_folder(make_client, tmp_path):
    client, gofile = await make_client(public=True)
    file = tmp_path / "a.txt"
    file.write_text("a")

    await client.upload_files(file, "my folder")

    assert gofile.updates == [("folder0", "public", "true")]


async def test_premium_account_still_lists_folders(make_client, tmp_path):
    client, gofile = await make_client(tier="premium")
    file = tmp_path / "a.txt"
    file.write_text("a")
    await client.upload_files(file, "my folder")
    client, _ = await make_client(gofile=FakeGofileView(gofile))
    await client.upload_files(file, "my folder")

    assert len(gofile.folders) == 1
    assert len(gofile.uploads) == 1


async def test_failed_upload_is_retried(make_client, tmp_path, no_sleep):
    client, gofile = await make_client(retries=3)
    gofile.failures_left = 2
    file = tmp_path / "a.txt"
    file.write_text("a")

    await client.upload_files(file)

    assert len(gofile.uploads) == 1


async def test_empty_file(make_client, tmp_path):
    client, gofile = await make_client()
    file = tmp_path / "empty.txt"
    file.touch()

    await client.upload_files(file)

    assert len(gofile.uploads) == 1
