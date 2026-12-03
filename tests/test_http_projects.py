import io
import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from zipfile import ZipFile

import pytest
from PIL import Image

STATE = "/api/project-state"
UPLOAD = "/api/images/upload"
DOWNLOAD = "/api/images/download"


def png_bytes(color):
    output = io.BytesIO()
    Image.new("RGB", (3, 2), color).save(output, format="PNG")
    return output.getvalue()


def post_browser_upload(client, *, target_root, filename, media_type, payload):
    # The Leptos client sends a FormData string (even for an empty root) before
    # each File, with the file's relative path in the filename parameter.
    boundary = "----WebKitFormBoundaryhvatFixture1"
    body = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="target_root"\r\n\r\n'
            f"{target_root}\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="files"; filename="{filename}"\r\n'
            f"Content-Type: {media_type}\r\n\r\n"
        ).encode()
        + payload
        + f"\r\n--{boundary}--\r\n".encode()
    )
    return client.post(
        UPLOAD,
        content=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )


@pytest.mark.parametrize(
    ("target_root", "filename"),
    [("Light", "Beach_light.png"), ("", "Light/Beach_light.png")],
    ids=("choose-file-in-existing-folder", "choose-folder-at-root"),
)
def test_browser_upload_after_loading_existing_image(server, target_root, filename):
    relative_path = "Light/Beach_light.png"
    original = server.data / relative_path
    original.parent.mkdir()
    source = png_bytes("red")
    original.write_bytes(source)

    client = server.client
    assert client.get("/api/info").json()["image_count"] == 1
    (image,) = client.get("/api/images").json()
    assert image["path"] == relative_path
    assert client.get("/api/capabilities").json()["features"][
        "managed_upload_keep_both"
    ]
    # A new project may have no saved annotations. That should not block uploads.
    assert client.get(STATE).status_code == 404
    bands_url = f"/api/images/{image['id'].replace(':', '%3A')}/bands"
    bands = client.get(bands_url)
    assert bands.status_code == 200
    assert bands.content[:4] == bytes((255, 0, 0, 255))

    bad_name = filename.removesuffix(".png") + ".txt"
    rejected = post_browser_upload(
        client,
        target_root=target_root,
        filename=bad_name,
        media_type="text/plain",
        payload=b"not a supported image",
    )
    assert rejected.status_code == 400
    assert "Unsupported file type: Light/Beach_light.txt" in rejected.text
    assert list(original.parent.iterdir()) == [original]

    replacement = png_bytes("blue")
    uploaded = post_browser_upload(
        client,
        target_root=target_root,
        filename=filename,
        media_type="image/png",
        payload=replacement,
    )
    assert uploaded.status_code == 201, uploaded.text
    new_path = "Light/Beach_light_v2.png"
    assert uploaded.json() == {"uploaded": 1, "files": [new_path]}
    assert original.read_bytes() == source
    assert (server.data / new_path).read_bytes() == replacement
    assert {entry["path"] for entry in client.get("/api/images").json()} == {
        relative_path,
        new_path,
    }


def bundle(value):
    return json.dumps(
        {
            "files": [
                {
                    "path": "annotations/default.json",
                    "bytes": list(value),
                    "mime_type": "application/json",
                }
            ],
        }
    ).encode()


def test_project_state_reloads_after_restart(restartable_server):
    initial = bundle(b'{"items":[]}')
    update = bundle(b'{"items":[{"id":12}]}')
    with restartable_server() as instance:
        client = instance.client
        assert client.get(STATE).status_code == 404
        assert client.put(STATE, content=initial).status_code == 204
        response = client.put(STATE + "/stream", content=iter([update[:7], update[7:]]))
        assert response.status_code == 204, response.text
        for invalid in (b"", b"{}", b'{"files":[{"path":"foo","bytes":[256]}]}'):
            assert client.put(STATE + "/stream", content=invalid).status_code == 400
        assert client.get(STATE).content == update
    with restartable_server() as instance:
        response = instance.client.get(STATE)
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        assert response.content == update
        assert [path.name for path in (instance.data / ".hvat").iterdir()] == [
            "project_annotations.hvatbundle.json"
        ]


def test_interrupted_state_save_releases_slot_without_overwriting(server):
    initial = bundle(b'{"items":[{"id":1}]}')
    updated = bundle(b'{"items":[{"id":2}]}')
    client = server.client
    assert client.put(STATE, content=initial).status_code == 204
    state_dir = server.data / ".hvat"
    with socket.create_connection(
        (client.base_url.host, client.base_url.port), timeout=5
    ) as partial:
        partial.sendall(
            b"PUT /api/project-state/stream HTTP/1.1\r\n"
            b"Host: localhost\r\nContent-Type: application/json\r\n"
            b"Content-Length: 100000\r\n\r\n"
            b'{"files":['
        )
        # Observe the request-owned temp before disconnecting, so this cannot
        # pass simply because the server never handled the partial upload.
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if list(state_dir.glob("*.tmp")):
                break
            time.sleep(0.02)
        else:
            pytest.fail("Partial save did not stage its body")
    assert client.get(STATE).content == initial
    assert client.put(STATE, content=updated).status_code == 204
    assert client.get(STATE).content == updated
    assert not list(state_dir.glob("*.tmp"))


def test_partial_upload_preserves_files_and_names(server):
    client = server.client
    assert client.get("/api/capabilities").json()["features"][
        "managed_upload_keep_both"
    ]
    first = client.post(
        UPLOAD,
        data={"target_root": "folder/sub/."},
        files=[("files", ("nested/data.png", b"original"))],
    )
    assert first.status_code == 201, first.text
    assert first.json() == {"uploaded": 1, "files": ["folder/sub/nested/data.png"]}
    duplicate = client.post(
        UPLOAD,
        data={"target_root": "folder/sub"},
        files=[
            ("files", ("nested/data.png", b"second")),
            ("files", ("nested/data.png", b"third")),
        ],
    )
    assert duplicate.status_code == 201, duplicate.text
    assert duplicate.json() == {
        "uploaded": 2,
        "files": ["folder/sub/nested/data_v2.png", "folder/sub/nested/data_v3.png"],
    }
    failure = client.post(
        UPLOAD,
        files=[("files", ("ok.png", b"fourth")), ("files", ("bad.txt", b"bad"))],
    )
    assert failure.status_code == 400, failure.text
    assert failure.text.startswith("PARTIAL_UPLOAD: 1 file(s) were kept")
    assert (server.data / "ok.png").read_bytes() == b"fourth"
    assert (server.data / "folder/sub/nested/data.png").read_bytes() == b"original"
    assert not (server.data / "bad.txt").exists()


def test_concurrent_uploads_use_distinct_destinations(server):
    original = server.data / "parallel.png"
    original.write_bytes(b"seed")

    def send(value):
        response = server.client.post(
            UPLOAD, files=[("files", ("parallel.png", value))]
        )
        assert response.status_code == 201, response.text
        return response.json()["files"][0], value

    with ThreadPoolExecutor(max_workers=4) as pool:
        result = dict(pool.map(send, [b"a", b"b", b"c", b"d"]))
    assert set(result) == {f"parallel_v{i}.png" for i in range(2, 6)}
    assert all(
        (server.data / path).read_bytes() == value for path, value in result.items()
    )
    assert original.read_bytes() == b"seed"
    assert len(list(server.data.iterdir())) == 5


@pytest.mark.parametrize("field_size, status", [(65537, 413), (12, 400)])
def test_upload_rejects_target_size_and_late_target(server, field_size, status):
    field = ("target_root", (None, b"a" * field_size))
    image = ("files", ("ok.png", b"good"))
    parts = [field, image] if status == 413 else [image, field]
    response = server.client.post(UPLOAD, files=parts)
    assert response.status_code == status, response.text
    assert (server.data / "ok.png").exists() == (status == 400)
    if status == 400:
        assert response.text.startswith("PARTIAL_UPLOAD: 1")


def test_multipart_overhead_after_completed_file(server):
    body = b'--test\r\nContent-Disposition: form-data; name="files"; filename="a.png"\r\n\r\nfirst\r\n--test--\r\n'
    response = server.client.post(
        UPLOAD,
        content=iter([body, b" " * (1024**2)]),
        headers={"Content-Type": "multipart/form-data; boundary=test"},
    )
    assert response.status_code == 413, response.text
    assert response.text.startswith("PARTIAL_UPLOAD: 1")
    assert (server.data / "a.png").read_bytes() == b"first"


def test_interrupted_multipart_preserves_only_completed_file(server):
    body = (
        b'--test\r\nContent-Disposition: form-data; name="files"; filename="a.png"\r\n\r\nfirst'
        b'\r\n--test\r\nContent-Disposition: form-data; name="files"; filename="b.png"\r\n\r\ntruncated'
    )
    response = server.client.post(
        UPLOAD,
        content=iter([body[:85], body[85:]]),
        headers={"Content-Type": "multipart/form-data; boundary=test"},
    )
    assert response.status_code == 400, response.text
    assert response.text.startswith("PARTIAL_UPLOAD: 1")
    assert {p.name: p.read_bytes() for p in server.data.iterdir()} == {
        "a.png": b"first"
    }


def test_upload_rejects_directory_symlinks_and_traversal(server):
    outside = server.data.parent / "outside"
    outside.mkdir()
    (server.data / "link").symlink_to(outside, target_is_directory=True)
    for name in ("../outside/x.png", "link/x.png"):
        response = server.client.post(UPLOAD, files=[("files", (name, b"bad"))])
        assert response.status_code == 400, response.text
    assert list(outside.iterdir()) == []


def test_archives_preserve_bytes_and_reject_stale_plan(server):
    client = server.client
    assert client.head(DOWNLOAD).status_code == 404
    (server.data / "nested").mkdir()
    (server.data / "nested/b.png").write_bytes(b"second")
    (server.data / "a.npy").write_bytes(b"first")
    head = client.head(DOWNLOAD)
    assert head.status_code == 200 and head.content == b""
    assert head.headers["content-type"] == "application/zip"
    expected = {"a.npy": b"first", "nested/b.png": b"second"}
    # The old full Rust server can panic if tower compression polls the ZIP
    # body after EOF. Test the archive contract independently of that layer.
    identity = {"Accept-Encoding": "identity"}
    full = client.get(DOWNLOAD, headers=identity)
    assert full.status_code == 200
    with ZipFile(io.BytesIO(full.content)) as zip_file:
        assert zip_file.namelist() == list(expected)
        assert {name: zip_file.read(name) for name in zip_file.namelist()} == expected
    features = client.get("/api/capabilities").json()
    assert features["features"]["project_state"] and features["features"]["downloads"]
    if server.profile == "simple":
        assert features["download_mode"] == "single_zip"
        assert client.get(DOWNLOAD + "/plan").status_code == 404
        return

    assert features["download_mode"] == "chunked"
    plan = client.get(DOWNLOAD + "/plan?part_size_mb=1").json()
    assert plan["part_size_bytes"] == 16 * 1024**2
    assert plan["total_files"] == 2 and plan["part_count"] == 1
    assert plan["total_bytes"] == 11
    part_url = DOWNLOAD + "/part/0"
    params = {"part_size_mb": 1, "plan_id": plan["plan_id"]}
    head = client.head(part_url, params=params)
    assert head.status_code == 200 and head.content == b""
    response = client.get(part_url, params=params, headers=identity)
    assert response.status_code == 200
    with ZipFile(io.BytesIO(response.content)) as zip_file:
        assert {name: zip_file.read(name) for name in zip_file.namelist()} == expected
    (server.data / "a.npy").write_bytes(b"changed size")
    assert client.get(part_url, params=params).status_code == 409
    assert client.head(part_url, params=params).status_code == 409
    assert client.get(DOWNLOAD + "/part/1").status_code == 404
