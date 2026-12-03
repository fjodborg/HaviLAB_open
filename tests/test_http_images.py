"""Wire assertions adapted from the Rust REST route and reconciliation tests."""

import io
import struct
import zlib
from urllib.parse import quote

import numpy as np
import pytest
from PIL import Image

PAYLOAD_HEADERS = {
    "x-hvat-payload": "rgba_layers_u8",
    "x-hvat-layout": "layer-major",
    "x-hvat-payload-version": "1",
}


def asset(relative, endpoint):
    image_id = "id:" + relative.encode().hex()
    return f"/api/images/{quote(image_id, safe='')}/{endpoint}"


def write_png(path, size=(3, 2)):
    Image.new("RGBA", size, (12, 34, 56, 7)).save(path)


def assert_payload(response, *, size, bands, layers, body):
    width, height = size
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/octet-stream"
    for key, value in (
        PAYLOAD_HEADERS
        | {
            "x-hvat-width": str(width),
            "x-hvat-height": str(height),
            "x-hvat-num-bands": str(bands),
            "x-hvat-num-layers": str(layers),
        }
    ).items():
        assert response.headers[key] == value
    assert len(response.content) == width * height * 4 * layers
    assert response.content == body


def test_info_catalog_and_capabilities(server):
    (server.data / "nested").mkdir()
    write_png(server.data / "nested/é sample.PNG")
    write_png(server.data / "a.png")
    (server.data / "ignored.txt").write_text("not an image")

    client = server.client
    assert client.get("/api/info").json() == {
        "name": "HTTP fixture",
        "version": "0.1.0",
        "image_count": 2,
    }
    catalog = client.get("/api/images?unknown=ignored")
    assert catalog.status_code == 200
    assert catalog.json() == [
        {
            "id": "id:" + relative.encode().hex(),
            "name": relative.rsplit("/", 1)[-1],
            "path": relative,
            "format": "PNG",
        }
        for relative in ("a.png", "nested/é sample.PNG")
    ]
    assert client.get(asset("nested/é sample.PNG", "bands")).status_code == 200
    assert client.get("/api/images/a_png/bands").status_code == 200
    caps = client.get("/api/capabilities").json()
    assert caps["protocol_version"] == 2
    assert caps["server"]["version"] == "0.1.0"
    assert caps["features"]["thumbnails"] is True
    assert caps["features"]["inference"] is False
    assert caps["features"]["sam"] is False
    assert caps["models"] == []
    for route in ("/api/info", "/api/images", "/api/capabilities"):
        head = client.head(route)
        assert head.status_code == 200 and head.content == b""
        assert head.headers["content-type"].startswith("application/json")
    assert client.get("/api/ws").status_code == 404


def test_standard_bands_and_cors(server):
    write_png(server.data / "image.png")
    response = server.client.get(
        asset("image.png", "bands"), headers={"Origin": "http://localhost:8010"}
    )
    assert_payload(
        response,
        size=(3, 2),
        bands=3,
        layers=2,
        body=bytes([12, 34, 56, 255]) * 6 + bytes([0, 0, 0, 255]) * 6,
    )
    assert response.headers["access-control-allow-origin"] == "*"
    exposed = set(
        response.headers["access-control-expose-headers"]
        .lower()
        .replace(" ", "")
        .split(",")
    )
    assert (
        "*" in exposed
        or {
            *PAYLOAD_HEADERS,
            "x-hvat-width",
            "x-hvat-height",
            "x-hvat-num-bands",
            "x-hvat-num-layers",
        }
        <= exposed
    )
    preflight = server.client.options(
        "/api/project-state",
        headers={
            "Origin": "http://localhost:8010",
            "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert preflight.is_success
    assert preflight.headers["access-control-allow-origin"] == "*"


@pytest.mark.parametrize("dtype", [">i2", "<f4", "<f8"])
def test_multiband_layer_bytes(server, dtype):
    # Global min/max (-8 to 8), BH(W) order, real fourth/eighth alpha bands,
    # and a ninth band which requires a third layer and implicit opaque alpha.
    values = np.arange(-8, 9, 2, dtype=dtype)
    data = np.empty((9, 2, 2), dtype=dtype, order="F")
    data[:, :, 0] = values[:, None]
    data[:, :, 1] = values[::-1, None]
    np.save(server.data / "bands.npy", data)
    response = server.client.get(asset("bands.npy", "bands"))
    assert_payload(
        response,
        size=(2, 2),
        bands=9,
        layers=3,
        body=(
            bytes([0, 31, 63, 95, 255, 223, 191, 159]) * 2
            + bytes([127, 159, 191, 223, 127, 95, 63, 31]) * 2
            + bytes([255, 0, 0, 255, 0, 0, 0, 255]) * 2
        ),
    )


def test_metadata_thumbnail_and_raw(server):
    path = server.data / "example.png"
    write_png(path)
    meta = server.client.get(asset(path.name, "meta"))
    assert meta.status_code == 200
    assert {
        key: meta.json()[key] for key in ("format", "width", "height", "bands")
    } == {
        "format": "PNG",
        "width": 3,
        "height": 2,
        "bands": 3,
    }
    pyramid = meta.json().get("pyramid")
    if server.profile == "full":
        assert pyramid["status"] in {"pending", "building", "ready"}
        assert pyramid["levels"][0] == {"level": 0, "width": 3, "height": 2}
    else:
        assert pyramid is None

    raw = server.client.get(asset(path.name, "raw"))
    assert raw.status_code == 200
    assert raw.headers["content-type"] == "application/octet-stream"
    assert "attachment" in raw.headers["content-disposition"]
    assert raw.content == path.read_bytes()
    thumb = server.client.get(asset(path.name, "thumbnail"))
    assert thumb.status_code == 200
    assert thumb.headers["content-type"] == "image/png"
    with Image.open(io.BytesIO(thumb.content)) as img:
        img.verify()
        assert img.size == (3, 2)


def test_invalid_missing_and_outside_images(server):
    (server.data / "bad.npy").write_bytes(b"not a NumPy file")
    write_png(server.data.parent / "outside.png")
    (server.data / "link.png").symlink_to(server.data.parent / "outside.png")
    assert server.client.get(asset("bad.npy", "bands")).status_code == 400
    for name in ("missing.png", "../outside.png", "link.png"):
        assert server.client.get(asset(name, "bands")).status_code == 404
    assert [item["name"] for item in server.client.get("/api/images").json()] == [
        "bad.npy"
    ]


def test_all_standard_formats(server):
    for suffix in ("png", "jpg", "jpeg", "gif", "webp", "bmp", "tiff", "tif"):
        path = server.data / f"gray.{suffix}"
        options = {"lossless": True} if suffix == "webp" else {}
        Image.new("RGB", (3, 2), (128, 128, 128)).save(path, **options)
        assert_payload(
            server.client.get(asset(path.name, "bands")),
            size=(3, 2),
            bands=3,
            layers=2,
            body=bytes([128, 128, 128, 255]) * 6 + bytes([0, 0, 0, 255]) * 6,
        )


def test_mismatched_standard_format_is_rejected(server):
    path = server.data / "wrong.png"
    Image.new("RGB", (3, 2)).save(path, format="BMP")
    response = server.client.get(asset(path.name, "bands"))
    # The reference treats standard raster decoder errors as server errors;
    # malformed NPY is separately classified as invalid user data (400).
    assert response.status_code == 500


def test_16_bit_grayscale_png(server):
    path = server.data / "16bit.png"
    Image.fromarray(np.array([[0, 129, 32768, 65535]], dtype="<u2")).save(path)
    assert_payload(
        server.client.get(asset(path.name, "bands")),
        size=(4, 1),
        bands=3,
        layers=2,
        body=(
            bytes([0, 0, 0, 255, 1, 1, 1, 255, 128, 128, 128, 255, 255, 255, 255, 255])
            + bytes([0, 0, 0, 255]) * 4
        ),
    )


@pytest.mark.parametrize("alpha", [False, True])
def test_16_bit_truecolor_png(server, alpha):
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    pixels = [(129, 255, 32768), (384, 65535, 0)]
    samples = [(*pixel, 7) if alpha else pixel for pixel in pixels]
    raw = b"".join(struct.pack(">" + "H" * len(pixel), *pixel) for pixel in samples)
    header = struct.pack(">IIBBBBB", 2, 1, 16, 6 if alpha else 2, 0, 0, 0)
    path = server.data / "16bit-rgb.png"
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\0" + raw))
        + chunk(b"IEND", b"")
    )
    assert_payload(
        server.client.get(asset(path.name, "bands")),
        size=(2, 1),
        bands=3,
        layers=2,
        body=bytes([1, 1, 128, 255, 1, 255, 0, 255] + [0, 0, 0, 255] * 2),
    )


def test_bands_follow_file_revision(server):
    path = server.data / "image.png"
    write_png(path, size=(32, 16))
    url = asset(path.name, "bands")
    old = server.client.get(url, headers={"Accept-Encoding": "gzip"})
    assert old.status_code == 200
    if server.profile == "full":
        assert old.headers["content-encoding"] == "gzip"
    assert old.content[:4] == bytes([12, 34, 56, 255])

    replacement = server.data / "replacement.tmp"
    Image.new("RGB", (32, 16), "red").save(replacement, format="PNG")
    replacement.replace(path)
    new = server.client.get(url)
    assert new.status_code == 200
    assert new.content[:4] == bytes([255, 0, 0, 255])


@pytest.mark.parametrize(
    "payload",
    [
        b"\x93NUMPY\x02\x00\xff\xff\xff\xff",
        b"\x93NUMPY\x01\x00\x20\x00{'descr': '<f4',",
    ],
)
def test_invalid_npy_layout(server, payload):
    path = server.data / "invalid.npy"
    path.write_bytes(payload)
    for endpoint in ("meta", "bands"):
        assert server.client.get(asset(path.name, endpoint)).status_code == 400
