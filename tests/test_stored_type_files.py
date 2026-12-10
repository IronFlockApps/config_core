"""3.4: type files in the app's file storage. import_type reads a file a user
attached in the app's chat tile (namespace and key) from a namespace the app
allows; export_type_file stores an exported file and returns its link. A fake
file store stands for the SDK's ``ironflock.files``."""

import asyncio

import pytest
import yaml

from config_core import FILE_TOPICS, MODEL_TOPICS, register_asset_model_tools
from config_core import stored_files
from test_asset_model import DEVICE_KEY, MODEL_KEYS, check, make, seed
from test_type_files import BUNDLED, CATALOG, install, plain_file, preset_file
from _fakes import FakeIronflock

NS = "chat-files"
CONVERSATION = "4b3f6a0e-2c1d-4e5f-8a9b-0c1d2e3f4a5b"
PACKER_FILE = plain_file({
    "id": "6f1c2d4e-0b7a-4c55-9d0e-3a5b8f7e2c11",
    "name": "Carton packer",
    "datapoints": [{"id": "state", "name": "State", "address": "DB1.DBW0",
                    "data_type": "INT"}],
})


class FileStoreError(Exception):
    def __init__(self, code, reason=None):
        super().__init__(reason or code)
        self.code = code
        self.reason = reason or code


class Info:
    def __init__(self, namespace, key, size, content_type, url):
        self.namespace, self.key, self.size = namespace, key, size
        self.content_type, self.url = content_type, url


class FakeFiles:
    """The SDK's FileStore as far as the tools use it: stat, get, put, url."""

    def __init__(self, base="https://files.example.test/f/7", fail=None, delay=0.0):
        self.objects = {}            # (namespace, key) -> (bytes, content type)
        self.calls = []
        self.base = base
        self.fail = dict(fail or {})  # method -> code
        self.delay = delay

    def add(self, key, data, namespace=NS, content_type="application/octet-stream"):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.objects[(namespace, key)] = (data, content_type)
        return key

    def _url(self, namespace, key):
        return f"{self.base}/{namespace}/{key}" if self.base else None

    async def _enter(self, method, namespace, key):
        self.calls.append((method, namespace, key))
        if self.delay:
            await asyncio.sleep(self.delay)
        if method in self.fail:
            raise FileStoreError(self.fail[method], "the service said: secret-line: x")

    async def stat(self, key, namespace="default"):
        await self._enter("stat", namespace, key)
        if (namespace, key) not in self.objects:
            raise FileStoreError("NO_SUCH_OBJECT")
        data, content_type = self.objects[(namespace, key)]
        return Info(namespace, key, len(data), content_type, self._url(namespace, key))

    async def get(self, key, namespace="default"):
        await self._enter("get", namespace, key)
        if (namespace, key) not in self.objects:
            raise FileStoreError("NO_SUCH_OBJECT")
        return self.objects[(namespace, key)][0]

    async def put(self, key, data, namespace="default", content_type=None):
        await self._enter("put", namespace, key)
        self.objects[(namespace, key)] = (bytes(data), content_type)
        return Info(namespace, key, len(data), content_type, self._url(namespace, key))

    async def url(self, key, namespace="default", version=None):
        return self._url(namespace, key)


def attached(name="carton-packer.type.yml"):
    return f"{CONVERSATION}/k3x9q2m7a1/{name}"


def setup(files=None, **cfg):
    fake = FakeIronflock(device_key=DEVICE_KEY, identity_keys=MODEL_KEYS)
    fake.files = files if files is not None else FakeFiles()
    cfg.setdefault("import_namespaces", (NS,))
    cfg.setdefault("export_namespace", NS)
    cfg.setdefault("bundled_presets", BUNDLED)
    fake, store, config, handlers = make(fake, **cfg)
    return fake, fake.files, handlers


def stored(h, key, namespace=NS, **kw):
    return h["import_type"](namespace=namespace, key=key, **kw)


def type_rows(fake):
    return [p for t, p in fake.payloads if t in ("asset_types", "asset_type_datapoints")]


def no_content(response, *texts):
    """Nothing of the file's text in a response."""
    dumped = repr(response)
    for text in texts:
        for line in text.splitlines():
            line = line.strip()
            if len(line) > 12:
                assert line not in dumped, line


# ------------------------------------------------------------------ import

async def test_an_attached_file_imports_like_the_same_file_pasted():
    fake, files, h = setup()
    key = files.add(attached(), PACKER_FILE)
    dry = check(await stored(h, key, dry_run=True))
    assert dry["ok"] and dry["result"] == "would_write" and not type_rows(fake)
    assert dry["source"] == {"namespace": NS, "key": key, "file_name": "carton-packer.type.yml",
                             "bytes": len(PACKER_FILE.encode())}
    pasted_fake, _, pasted = setup()
    pasted_dry = check(await install(pasted, PACKER_FILE, dry_run=True))
    same = ("result", "kind", "asset_type_id", "datapoints", "needs_confirmation")
    assert {k: dry.get(k) for k in same} == {k: pasted_dry.get(k) for k in same}
    done = check(await stored(h, key))
    assert done["ok"] and done["result"] == "written", done
    again = check(await install(pasted, PACKER_FILE))
    rows = lambda f: sorted((t, p.get("asset_type_id"), p.get("datapoint_id"), p.get("name"))
                            for t, p in f.payloads)
    assert rows(fake) == rows(pasted_fake)
    assert again["result"] == "written"
    # the file is read, never written or removed
    assert {c[0] for c in files.calls} == {"stat", "get"}


async def test_the_confirm_of_a_stored_files_dry_run_also_takes_the_pasted_text():
    fake, files, h = setup()
    check(await install(h, PACKER_FILE))
    changed = PACKER_FILE.replace("Carton packer", "Carton packer P200")
    key = files.add(attached(), changed)
    plain = check(await stored(h, key))
    assert plain["code"] == "confirmation_required" and plain["source"]["key"] == key
    dry = check(await stored(h, key, dry_run=True))
    assert dry["needs_confirmation"] and dry["confirm"]
    # the token fingerprints the file and the change, not where it came from
    done = check(await install(h, changed, confirm=dry["confirm"]))
    assert done["ok"] and done["result"] == "written", done


async def test_a_preset_file_attached_installs_the_preset():
    fake, files, h = setup()
    key = files.add(attached("acme.preset.yaml"), preset_file(), content_type="application/yaml")
    response = check(await stored(h, key))
    assert response["ok"] and response["kind"] == "preset" and response["source"]["key"] == key


async def test_a_byte_order_mark_is_dropped():
    fake, files, h = setup()
    key = files.add(attached(), b"\xef\xbb\xbf" + PACKER_FILE.encode())
    assert check(await stored(h, key))["result"] == "written"


@pytest.mark.parametrize("kwargs, problem", [
    ({"file": PACKER_FILE, "namespace": NS, "key": "a/b/c.yml"}, "not both"),
    ({}, "no type file"),
    ({"file": "   "}, "no type file"),
    ({"namespace": NS}, "belong together"),
    ({"key": "a/b/c.yml"}, "belong together"),
])
async def test_exactly_one_source(kwargs, problem):
    fake, files, h = setup()
    response = check(await h["import_type"](**kwargs))
    assert response["code"] == "invalid_value" and response["result"] == "refused"
    assert problem in " ".join(response["problems"])
    assert not files.calls and not type_rows(fake)


async def test_without_allowed_namespaces_a_stored_file_is_refused_and_text_still_works():
    fake, files, h = setup(import_namespaces=())
    key = files.add(attached(), PACKER_FILE)
    response = check(await stored(h, key))
    assert response["code"] == "files_unavailable" and "paste" in response["hint"]
    assert not files.calls
    assert check(await install(h, PACKER_FILE))["result"] == "written"


async def test_without_a_file_store_a_stored_file_is_refused():
    fake, files, h = setup()
    del fake.files
    response = check(await stored(h, attached()))
    assert response["code"] == "files_unavailable"


async def test_another_namespace_is_refused_before_anything_is_read():
    fake, files, h = setup()
    files.add("x/y/carton.yml", PACKER_FILE, namespace="device-docs")
    response = check(await stored(h, "x/y/carton.yml", namespace="device-docs"))
    assert response["code"] == "namespace_not_allowed"
    assert response["allowed_namespaces"] == [NS]
    assert not files.calls and not type_rows(fake)


@pytest.mark.parametrize("key", [
    "../other-app/secret.yml", "a/../b.yml", "a/./b.yml", "/a/b.yml", "a/b.yml/", "a//b.yml",
    "a\\b.yml", "a/b\x00.yml", "a/\nb.yml", "", "   ", 42, "x" * 901,
])
async def test_a_malformed_key_is_refused_before_anything_is_read(key):
    fake, files, h = setup()
    response = check(await stored(h, key))
    assert response["code"] == "invalid_value", response
    assert not files.calls


async def test_a_missing_file_is_not_found():
    fake, files, h = setup()
    response = check(await stored(h, attached()))
    assert response["code"] == "not_found" and "attach it again" in response["hint"]
    assert response["source"]["key"] == attached()


async def test_a_file_over_the_limit_is_refused_by_its_size_before_it_is_read():
    fake, files, h = setup()
    big = "# " + "x" * (512 * 1024) + "\n" + PACKER_FILE
    key = files.add(attached(), big)
    response = check(await stored(h, key))
    assert response["code"] == "limit_exceeded" and response["source"]["bytes"] > 512 * 1024
    assert [c[0] for c in files.calls] == ["stat"]
    no_content(response, big)


async def test_a_file_over_the_limit_is_refused_also_without_stat():
    fake, files, h = setup()
    files.stat = None
    key = files.add(attached(), "# " + "x" * (512 * 1024) + "\n" + PACKER_FILE)
    response = check(await stored(h, key))
    assert response["code"] == "limit_exceeded"
    assert [c[0] for c in files.calls] == ["get"]


@pytest.mark.parametrize("data, content_type, looks", [
    (b"%PDF-1.7\n\xe2\xe3\xcf\xd3 manual", "application/octet-stream", "PDF"),
    (b"\x89PNG\r\n\x1a\n\x00\x00", "application/octet-stream", "PNG"),
    (b"\xff\xd8\xff\xe0\x00\x10JFIF", "application/octet-stream", "JPEG"),
    (b"PK\x03\x04\x14\x00\x06\x00", "application/octet-stream", "zip"),
    ("type: x".encode("utf-16"), "text/plain", "UTF-16"),
    (b"type:\n  name: Pr\xfcfstand\n", "text/plain", "binary"),
    (b"type:\x00\x00", "text/plain", "binary"),
])
async def test_bytes_that_are_not_utf8_text_are_refused_without_their_content(
        data, content_type, looks):
    fake, files, h = setup()
    key = files.add(attached("tags.yml"), data, content_type=content_type)
    response = check(await stored(h, key))
    assert response["code"] == "not_text", response
    assert looks in " ".join(response["problems"])
    assert "Pr" not in repr(response) and "JFIF" not in repr(response)
    assert not type_rows(fake)


@pytest.mark.parametrize("content_type", ["application/pdf", "image/jpeg", "image/png"])
async def test_a_manual_or_a_photo_is_refused_by_its_stored_type_before_it_is_read(content_type):
    fake, files, h = setup()
    key = files.add(attached("nameplate.jpg"), b"\xff\xd8\xff", content_type=content_type)
    response = check(await stored(h, key))
    assert response["code"] == "not_text" and content_type in response["problems"][0]
    assert [c[0] for c in files.calls] == ["stat"]


async def test_a_stored_file_that_is_not_a_type_file_is_refused_like_pasted_text():
    fake, files, h = setup()
    key = files.add(attached("tags.csv"), "name;address\nState;DB1.DBW0\n", content_type="text/csv")
    response = check(await stored(h, key))
    assert response["code"] == "invalid_value" and response["source"]["file_name"] == "tags.csv"
    assert not type_rows(fake)


@pytest.mark.parametrize("code", ["NOT_AUTHORIZED", "NO_SUCH_NAMESPACE", "NOT_AVAILABLE"])
async def test_a_failed_read_names_the_code_and_not_the_services_prose(code):
    fake, files, h = setup(files=FakeFiles(fail={"get": code}))
    key = files.add(attached(), PACKER_FILE)
    response = check(await stored(h, key))
    assert response["status"] == "failed" and response["code"] == "file_read_failed"
    assert response["file_error"] == code and "secret-line" not in repr(response)
    assert not type_rows(fake)


async def test_a_read_that_hangs_is_cut(monkeypatch):
    monkeypatch.setattr(stored_files, "FILE_IO_TIMEOUT", 0.05)
    fake, files, h = setup(files=FakeFiles(delay=1.0))
    key = files.add(attached(), PACKER_FILE)
    response = check(await stored(h, key))
    assert response["code"] == "file_read_failed" and response["file_error"] == "TIMEOUT"


async def test_the_rpc_takes_namespace_and_key_as_keywords_and_positionally():
    fake, files, h = setup()
    key = files.add(attached(), PACKER_FILE)
    response = check(await h["import_type"]({"namespace": NS, "key": key, "dry_run": True}))
    assert response["result"] == "would_write"
    response = check(await h["import_type"](None, True, None, None, NS, key))
    assert response["result"] == "would_write"


# ------------------------------------------------------------------ export

async def new_type(h):
    response = check(await install(h, PACKER_FILE))
    assert response["ok"], response
    return response["asset_type_id"]


async def test_export_type_file_stores_the_file_and_returns_a_link():
    fake, files, h = setup()
    tid = await new_type(h)
    before = list(fake.payloads)
    response = check(await h["export_type_file"](asset_type_id=tid))
    assert response["ok"] and response["stored"] is True and "file" not in response
    key = response["key"]
    assert response["namespace"] == NS and response["file_name"] == "carton-packer.type.yml"
    parts = key.split("/")
    assert parts[0] == "type-exports" and len(parts) == 4 and parts[3] == response["file_name"]
    assert len(parts[2]) == 32 and int(parts[2], 16) >= 0
    assert response["url"] == f"https://files.example.test/f/7/{NS}/{key}"
    data, content_type = files.objects[(NS, key)]
    assert content_type == "application/yaml" and response["bytes"] == len(data)
    # the stored file is exactly what export_type gives, and imports unchanged
    plain = check(await h["export_type"](asset_type_id=tid))
    assert data.decode("utf-8") == plain["file"]
    assert fake.payloads == before
    assert "link" in response["hint"]
    other_fake, other_files, other = setup()
    other_files.add(attached(), data)
    imported = check(await stored(other, attached()))
    assert imported["result"] == "written" and imported["asset_type_id"] == tid


async def test_two_exports_never_share_a_key():
    fake, files, h = setup()
    tid = await new_type(h)
    keys = {check(await h["export_type_file"](asset_type_id=tid))["key"] for _ in range(5)}
    assert len(keys) == 5


async def test_export_without_a_link_returns_the_text_as_well():
    fake, files, h = setup(files=FakeFiles(base=None))
    tid = await new_type(h)
    response = check(await h["export_type_file"](asset_type_id=tid))
    assert response["ok"] and response["url"] is None and response["file"].startswith("type:")
    assert "as text" in response["hint"]


@pytest.mark.parametrize("code", ["CONTENT_TYPE_NOT_ALLOWED", "QUOTA_EXCEEDED", "NOT_AUTHORIZED"])
async def test_a_refused_store_is_a_failure_with_the_code(code):
    fake, files, h = setup(files=FakeFiles(fail={"put": code}))
    tid = await new_type(h)
    response = check(await h["export_type_file"](asset_type_id=tid))
    assert response["status"] == "failed" and response["code"] == "file_write_failed"
    assert response["file_error"] == code and "export_type" in response["hint"]
    assert "secret-line" not in repr(response)


async def test_export_type_file_refuses_what_export_type_refuses():
    fake, files, h = setup()
    response = check(await h["export_type_file"](asset_type_id="no such type"))
    assert response["code"] == "not_found" and not files.calls


async def test_export_type_file_without_a_file_store():
    fake, files, h = setup()
    tid = await new_type(h)
    del fake.files
    response = check(await h["export_type_file"](asset_type_id=tid))
    assert response["code"] == "files_unavailable"


async def test_plain_export_type_is_unchanged_and_stores_nothing():
    fake, files, h = setup()
    tid = await new_type(h)
    response = check(await h["export_type"](asset_type_id=tid))
    assert response["file"].startswith("type:") and "url" not in response
    assert not [c for c in files.calls if c[0] == "put"]


# ------------------------------------------------------------ registration

async def test_the_file_topic_is_registered_only_with_an_export_namespace():
    assert FILE_TOPICS == {"export_type_file": "app_asset_types.export_file"}
    assert not set(FILE_TOPICS.values()) & set(MODEL_TOPICS.values())
    plain = FakeIronflock(device_key=DEVICE_KEY)
    assert await register_asset_model_tools(plain, device_key=DEVICE_KEY) == []
    assert set(plain.registered) == set(MODEL_TOPICS.values())
    reading = FakeIronflock(device_key=DEVICE_KEY)
    assert await register_asset_model_tools(reading, device_key=DEVICE_KEY,
                                            import_namespaces=(NS,)) == []
    assert set(reading.registered) == set(MODEL_TOPICS.values())
    full = FakeIronflock(device_key=DEVICE_KEY)
    assert await register_asset_model_tools(full, device_key=DEVICE_KEY,
                                            import_namespaces=(NS,),
                                            export_namespace=NS) == []
    assert set(full.registered) == set(MODEL_TOPICS.values()) | set(FILE_TOPICS.values())
    renamed = FakeIronflock(device_key=DEVICE_KEY)
    await register_asset_model_tools(renamed, device_key=DEVICE_KEY, export_namespace=NS,
                                     topics={"export_type_file": "x.export_file",
                                             "import_type": None})
    assert "x.export_file" in renamed.registered
    assert "app_asset_types.import" not in renamed.registered
    # a rename of the file tool without an export namespace registers nothing
    none = FakeIronflock(device_key=DEVICE_KEY)
    await register_asset_model_tools(none, device_key=DEVICE_KEY,
                                     topics={"export_type_file": "x.export_file"})
    assert set(none.registered) == set(MODEL_TOPICS.values())


async def test_registered_tools_read_and_store_through_the_sdk_handle():
    fake = FakeIronflock(device_key=DEVICE_KEY, identity_keys=MODEL_KEYS)
    fake.files = FakeFiles()
    await register_asset_model_tools(fake, device_key=DEVICE_KEY, import_namespaces=[NS],
                                     export_namespace=NS)
    key = fake.files.add(attached(), PACKER_FILE)
    imported = check(await fake.registered["app_asset_types.import"](namespace=NS, key=key))
    assert imported["result"] == "written"
    exported = check(await fake.registered["app_asset_types.export_file"](
        asset_type_id=imported["asset_type_id"]))
    assert exported["ok"] and exported["url"]


def test_a_namespace_given_as_one_string_is_one_namespace():
    from config_core.model import ModelConfig
    assert ModelConfig(import_namespaces=NS).import_namespaces == (NS,)
