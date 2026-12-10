"""Type files in the app's file storage (3.4): reading a file a user attached
in a chat tile, and storing an exported file behind a link.

An IronFlock chat tile with ``fileNamespace`` stores every file a user
attaches in that file namespace of the app, under
``<conversation id>/<random>/<file name>``, and tells the agent the file's
namespace and key. ``import_type`` takes those two instead of the text;
``export_type_file`` stores an exported file and returns its link. Both go
through the SDK's file store (``ironflock.files``), which this module only
calls; it never imports the SDK.

The rules, all checked before a byte is read:

* Only the namespaces the app names (``register_asset_model_tools``'
  ``import_namespaces``) are read; none by default.
* A key is a path of non-empty segments: no ``.`` or ``..`` segment, no
  leading or trailing ``/``, no ``\\`` and no control character.
* The size the file service reports is checked against the type-file limit
  first, and the bytes read are checked again.
* The bytes must be UTF-8 text (a byte order mark is dropped).

No refusal or failure carries the file's content, nor the file service's
prose (only its code): the content is the user's, and the prose may quote
it.
"""

import asyncio
import datetime
import uuid

from . import typefiles as tf

# One read or write of a type file, at most (the platform cuts a tool call
# at 30 seconds; the import's own reads and writes follow).
FILE_IO_TIMEOUT = 15.0
# Where export_type_file stores a file in its namespace:
# type-exports/<day>/<random>/<file name>.
EXPORT_PREFIX = "type-exports"
EXPORT_CONTENT_TYPE = "application/yaml"
KEY_MAX_BYTES = 900          # the file service's limit
_SHOWN_KEY_CHARS = 120       # of a refused key, in a problem


class FileProblem(Exception):
    """A refusal or failure of a stored-file step: ``code``, ``problems``,
    ``hint``, ``failed`` (True: the platform failed, not the input) and
    ``extra`` fields for the response."""

    def __init__(self, code, problems, hint, failed=False, **extra):
        super().__init__(code)
        self.code = code
        self.problems = list(problems)
        self.hint = hint
        self.failed = failed
        self.extra = extra


def _shown(text):
    text = str(text)
    return repr(text if len(text) <= _SHOWN_KEY_CHARS else text[:_SHOWN_KEY_CHARS] + "...")


def key_problem(key):
    """Why ``key`` is not a key the tools read, or None."""
    if not isinstance(key, str) or not key.strip():
        return "key must be the stored file's key, as the chat gave it"
    if len(key.encode("utf-8")) > KEY_MAX_BYTES:
        return f"key is longer than {KEY_MAX_BYTES} bytes"
    if any(ord(c) < 32 or ord(c) == 127 for c in key) or "\\" in key:
        return f"key {_shown(key)} holds a control character or a backslash"
    segments = key.split("/")
    if any(s == "" for s in segments):
        return f"key {_shown(key)} has an empty segment (a leading, trailing or double /)"
    if any(s in (".", "..") for s in segments):
        return f"key {_shown(key)} has a . or .. segment"
    return None


def file_name_of(key):
    """The file name of a key: its last segment."""
    return key.rsplit("/", 1)[-1]


def _files(ironflock):
    try:
        return getattr(ironflock, "files", None)
    except Exception:
        return None


def _unavailable(what):
    return FileProblem(
        "files_unavailable",
        [f"{what}: this app does not let the tools use its file storage here"],
        "Ask the user to paste the type file as text into the chat and pass it as file.")


def _looks_like(data):
    """What binary content looks like, for the refusal (never the content)."""
    head = bytes(data[:16])
    if head.startswith(b"%PDF"):
        return "a PDF document"
    if head.startswith(b"\x89PNG"):
        return "a PNG image"
    if head.startswith(b"\xff\xd8\xff"):
        return "a JPEG image"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "a GIF image"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "a WebP image"
    if head.startswith(b"PK\x03\x04"):
        return "a zip archive (an Excel or Word file, an AASX package, ...)"
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "UTF-16 text (save it as UTF-8)"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "an old Office document (.xls, .doc)"
    return "binary data"


def _not_text(name, data):
    return FileProblem(
        "not_text",
        [f"{name!r} is {_looks_like(data)}, not a type file: a type file is YAML text in UTF-8"],
        "A type file is the YAML export_type gives. A manual, a photo or a tag list is not "
        "imported: read it and write the type from it instead. Nothing was written.")


async def read_type_file(ironflock, allowed, namespace, key, timeout=None):
    """``(text, source)`` of a stored type file; raises ``FileProblem``.

    ``source`` is ``{namespace, key, file_name, bytes}``."""
    limit = tf.MAX_FILE_BYTES
    timeout = FILE_IO_TIMEOUT if timeout is None else timeout
    if not isinstance(namespace, str) or not namespace.strip():
        raise FileProblem("invalid_value", ["namespace must name the file's namespace"],
                          "Pass namespace and key exactly as the chat named the attached file.")
    allowed = tuple(allowed or ())
    if not allowed:
        raise _unavailable("a stored file cannot be read")
    if namespace not in allowed:
        raise FileProblem(
            "namespace_not_allowed",
            [f"namespace {_shown(namespace)} is not one the tools read; they read "
             f"{', '.join(repr(n) for n in allowed)}"],
            "Only files attached in this app's own chat are read. Ask the user to attach the "
            "file there, or to paste its text. Nothing was written.",
            allowed_namespaces=list(allowed))
    problem = key_problem(key)
    if problem:
        raise FileProblem("invalid_value", [problem],
                          "Pass the key exactly as the chat named the attached file.")
    files = _files(ironflock)
    if files is None:
        raise _unavailable("no file storage on this gateway")
    name = file_name_of(key)
    source = {"namespace": namespace, "key": key, "file_name": name}

    async def call(coro):
        try:
            return await asyncio.wait_for(coro, timeout)
        except FileProblem:
            raise
        except asyncio.TimeoutError:
            raise FileProblem("file_read_failed", [f"reading {name!r} took longer than "
                                                   f"{timeout:g} s"],
                              "Try once more; if it fails again, ask the user to paste the "
                              "file's text.", failed=True, file_error="TIMEOUT", source=source)
        except Exception as e:
            code = str(getattr(e, "code", "") or type(e).__name__)
            if code == "NO_SUCH_OBJECT":
                raise FileProblem(
                    "not_found", [f"no file {_shown(key)} in {namespace!r}"],
                    "The file is gone (attached files are deleted after a while) or the key "
                    "is not the one the chat gave. Ask the user to attach it again.",
                    source=source)
            raise FileProblem(
                "file_read_failed", [f"the file storage refused to read {name!r} ({code})"],
                "Ask the user to paste the file's text instead; tell the app's operator if "
                "it keeps failing.", failed=True, file_error=code, source=source)

    stat = getattr(files, "stat", None)
    if callable(stat):
        info = await call(stat(key, namespace=namespace))
        size = getattr(info, "size", None)
        if isinstance(size, int) and size > limit:
            raise FileProblem(
                "limit_exceeded",
                [f"{name!r} is {size // 1024} KiB; a type file is at most {limit // 1024} KiB"],
                "A type file holds one type; check that this is the file. Nothing was "
                "written.", source={**source, "bytes": size})
        content_type = str(getattr(info, "content_type", "") or "")
        if content_type == "application/pdf" or content_type.startswith(("image/", "video/",
                                                                         "audio/")):
            raise FileProblem(
                "not_text",
                [f"{name!r} is stored as {content_type}, not a type file: a type file is YAML "
                 "text in UTF-8"],
                "A type file is the YAML export_type gives. A manual or a photo is not "
                "imported: read it and write the type from it instead. Nothing was written.",
                source={**source, "bytes": size})
    data = await call(files.get(key, namespace=namespace))
    if not isinstance(data, (bytes, bytearray)):
        raise FileProblem("file_read_failed", [f"the file storage gave no bytes for {name!r}"],
                          "Ask the user to paste the file's text instead.", failed=True,
                          file_error="NO_BYTES", source=source)
    source["bytes"] = len(data)
    if len(data) > limit:
        raise FileProblem(
            "limit_exceeded",
            [f"{name!r} is {len(data) // 1024} KiB; a type file is at most {limit // 1024} KiB"],
            "A type file holds one type; check that this is the file. Nothing was written.",
            source=source)
    try:
        text = bytes(data).decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _not_text(name, data) from None
    if "\x00" in text:
        raise _not_text(name, data)
    return text, source


def export_key(file_name, today=None):
    """``type-exports/<YYYY-MM-DD>/<32 random hex>/<file name>``: the random
    segment keeps two exports apart (a put replaces what a key held), the
    day keeps the namespace browsable, the file name is what a download is
    called. Nothing in it is secret: the type's name is shown to anyone who
    may read the project's data, and so is the file."""
    day = (today or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%d")
    return f"{EXPORT_PREFIX}/{day}/{uuid.uuid4().hex}/{file_name}"


async def store_type_file(ironflock, namespace, file_name, text, timeout=None):
    """``{namespace, key, file_name, bytes, url}`` of the stored file; raises
    ``FileProblem``. ``url`` is None where the deployment has no file edge."""
    timeout = FILE_IO_TIMEOUT if timeout is None else timeout
    if not namespace:
        raise _unavailable("an exported file cannot be stored")
    files = _files(ironflock)
    if files is None:
        raise _unavailable("no file storage on this gateway")
    key = export_key(file_name)
    data = text.encode("utf-8")
    stored = {"namespace": namespace, "key": key, "file_name": file_name, "bytes": len(data)}
    try:
        info = await asyncio.wait_for(
            files.put(key, data, namespace=namespace, content_type=EXPORT_CONTENT_TYPE), timeout)
        url = getattr(info, "url", None)
        if not url and callable(getattr(files, "url", None)):
            url = await asyncio.wait_for(files.url(key, namespace=namespace), timeout)
    except asyncio.TimeoutError:
        raise FileProblem("file_write_failed", [f"storing {file_name!r} took longer than "
                                                f"{timeout:g} s"],
                          "Try once more, or give the user the file as text (export_type).",
                          failed=True, file_error="TIMEOUT") from None
    except Exception as e:
        code = str(getattr(e, "code", "") or type(e).__name__)
        problems = [f"the file storage refused to store {file_name!r} ({code})"]
        if code == "CONTENT_TYPE_NOT_ALLOWED":
            problems.append(f"the namespace {namespace!r} must accept {EXPORT_CONTENT_TYPE}")
        raise FileProblem("file_write_failed", problems,
                          "Give the user the file as text instead (export_type).",
                          failed=True, file_error=code) from None
    stored["url"] = url or None
    return stored
