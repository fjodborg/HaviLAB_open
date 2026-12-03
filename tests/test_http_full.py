import io
import time

import numpy as np
from PIL import Image, ImageDraw
from test_http_images import asset

PENDING = {"pending", "building"}


def test_pyramid_ready_after_startup_and_cached_on_restart(restartable_server):
    with restartable_server() as instance:
        path = instance.data / "pyramid.npy"
        values = np.zeros((5, 257, 513), dtype=np.uint8)
        values[0] = 1
        values[3] = 1
        np.save(path, values)
        profile = instance.profile

    for _ in range(2):
        with restartable_server() as instance:
            client = instance.client
            url = asset(path.name, "meta")
            if profile == "simple":
                assert client.get(url).json().get("pyramid") is None
                return
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                pyramid = client.get(url).json()["pyramid"]
                if pyramid["status"] not in PENDING:
                    break
                time.sleep(0.05)
            assert pyramid == {
                "status": "ready",
                "levels": [
                    {"level": 0, "width": 513, "height": 257},
                    {"level": 1, "width": 257, "height": 129},
                    {"level": 2, "width": 129, "height": 65},
                ],
            }
            response = client.get(asset(path.name, "thumbnail"))
            with Image.open(io.BytesIO(response.content)) as thumbnail:
                assert thumbnail.size == (129, 65)
                assert thumbnail.convert("RGBA").getpixel((20, 20)) == (255, 0, 0, 255)


def test_full_metrics_include_band_and_model_errors(server):
    client = server.client
    if server.profile == "simple":
        assert client.get("/api/metrics").status_code == 404
        return
    Image.new("RGB", (12, 8)).save(server.data / "small.png")
    assert client.get(asset("small.png", "bands")).status_code == 200
    assert client.get(asset("does-not-exist.png", "bands")).status_code == 404
    payload = {
        "model_id": "sam-base",
        "image_id": "unused",
        "inputs": {"points": [{"x": 3, "y": 5, "label": 1}]},
    }
    for endpoint in ("infer", "warm"):
        response = client.post(f"/api/sam/{endpoint}", json=payload)
        assert (
            response.status_code == 503
            and response.json()["code"] == "model_unavailable"
        )
    stats = client.get("/api/metrics").json()
    assert {"image_bands", "sam_infer", "sam_warm"} == stats.keys()
    assert stats["image_bands"]["requests"] == 2
    for name, counter in stats.items():
        assert counter["errors"] == 1
        assert counter["requests"] == (2 if name == "image_bands" else 1)
        assert 0 <= counter["avg_latency_ms"] <= counter["max_latency_ms"]


def test_sam_real_model_handles_warm_points_and_box(sam_server):
    img = Image.new("RGB", (256, 256), "#222222")
    ImageDraw.Draw(img).rectangle((64, 70, 191, 185), fill="#f0f0f0")
    img.save(sam_server.data / "square.png")
    client = sam_server.client
    cap = client.get("/api/capabilities").json()
    assert cap["features"]["inference"] and cap["features"]["sam"]
    model = cap["models"][0]
    assert (model["id"], model["type"]) == ("sam-base", "segmentation")
    assert model["name"] == "Segment Anything (Tiny)"
    assert [spec["type"] for spec in model["inputs"]] == ["point_list", "bbox"]
    base = {"model_id": model["id"], "image_id": "id:" + b"square.png".hex()}
    warm = client.post("/api/sam/warm", json=base, timeout=40)
    assert warm.status_code == 202, warm.text
    outputs = []
    for inputs in (
        {"points": [{"x": 128, "y": 128, "label": 1}]},
        {"points": [[128, 128]], "labels": [1]},
        {"points": [[128, 128]], "labels": [1], "box": [62, 68, 193, 187]},
    ):
        response = client.post(
            "/api/sam/infer", json=base | {"inputs": inputs}, timeout=40
        )
        assert response.status_code == 200, response.text
        result = response.json()
        polygons, scores = result["masks"], result["scores"]
        assert len(polygons) == len(scores) and polygons
        best = np.array(polygons[int(np.argmax(scores))]).reshape(-1, 2)
        assert len(best) > 3
        np.testing.assert_allclose(best.min(0), [64, 70], atol=12)
        np.testing.assert_allclose(best.max(0), [191, 185], atol=12)
        outputs.append(result)
    assert outputs[0] == outputs[1]
    no_label = client.post(
        "/api/sam/infer", json=base | {"inputs": {"points": [[128, 128]]}}
    )
    assert no_label.status_code == 400 and no_label.json()["code"] == "invalid_inputs"
    missing = client.post("/api/sam/warm", json=base | {"image_id": "missing"})
    assert missing.status_code == 404 and missing.json()["code"] == "image_not_found"
