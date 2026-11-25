from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from creatoros.storage import ContentRevision
from creatoros.web.artifacts import StudioArtifacts
from creatoros.web.card_previews import CardPreviewCache, _encode_webp
from tests.studio_review_fixtures import make_fixture


class CardPreviewTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db, self.runs, self.producer, self.app = make_fixture(Path(temporary.name))
        self.addCleanup(self.db.close)
        self.producer.count = 2
        self.run = self.runs.create("review-1")
        self.runs.execute(self.run.id)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        detail = self.client.get(f"/api/runs/{self.run.id}").json()
        self.revision = detail["revisions"][0]
        self.original_url = self.revision["cards"][0]["url"]
        self.image = Path(self.runs.repository.get_revision(self.revision["id"]).artifact_directory) / "images/01.png"

    def preview_url(self, width=96):
        path, query = self.original_url.split("?", 1)
        return f"{path}/preview?{query}&width={width}"

    def test_scaled_webp_cache_and_exact_original(self):
        before = self.image.read_bytes()
        contents = sorted(self.image.parents[1].rglob("*"))
        preview = self.client.get(self.preview_url())
        self.assertEqual(preview.status_code, 200, preview.text if not preview.is_success else "")
        self.assertEqual(preview.headers["content-type"], "image/webp")
        self.assertIn("private", preview.headers["cache-control"])
        self.assertEqual(preview.headers["x-content-type-options"], "nosniff")
        with Image.open(BytesIO(preview.content)) as rendered:
            self.assertEqual(rendered.size, (96, 138))

        with patch.object(StudioArtifacts, "image", side_effect=AssertionError("cache hit read the original")):
            same = self.client.get(self.preview_url())
            self.assertEqual(same.content, preview.content)
            cached = self.client.get(self.preview_url(), headers={"If-None-Match": f'"old", W/{preview.headers["etag"]}'})
            self.assertEqual(cached.status_code, 304)
            self.assertEqual(cached.content, b"")
            self.assertEqual(cached.headers["etag"], preview.headers["etag"])
            self.assertEqual(cached.headers["cache-control"], preview.headers["cache-control"])

        for width in (480, 640):
            wider = self.client.get(self.preview_url(width))
            self.assertEqual(wider.status_code, 200)
            with Image.open(BytesIO(wider.content)) as rendered:
                self.assertEqual(rendered.size, (320, 460))
        original = self.client.get(self.original_url, headers={"If-None-Match": preview.headers["etag"]})
        self.assertEqual(original.status_code, 200)
        self.assertEqual(original.headers["cache-control"], "no-store")
        self.assertEqual(original.headers["content-type"], "image/png")
        self.assertEqual(original.content, before)
        self.assertEqual(self.image.read_bytes(), before)
        self.assertEqual(sorted(self.image.parents[1].rglob("*")), contents)

    def test_scope_and_checksum_checked_before_conditional_response(self):
        url = self.preview_url()
        preview = self.client.get(url)
        self.assertEqual(preview.status_code, 200)
        headers = {"If-None-Match": preview.headers["etag"]}
        digest = self.revision["review_digest"]
        checksum = url.split("checksum=")[1].split("&")[0]
        other_checksum = self.revision["cards"][1]["url"].split("checksum=")[1]
        second_run = self.runs.create("review-2")
        for candidate, status in (
            (url.replace(digest, "0" * 64), 409),
            (url.replace(checksum, other_checksum), 409),
            (url.replace("/cards/1/", "/cards/3/"), 404),
            (url.replace(self.run.id, second_run.id), 404),
            (self.preview_url(960), 422),
        ):
            with self.subTest(candidate=candidate):
                self.assertEqual(self.client.get(candidate, headers=headers).status_code, status)

        session = self.client.post("/api/agent/sessions", json={"creator_id": "review-lab"})
        self.assertEqual(session.status_code, 201)
        scoped = {**headers, "X-CreatorOS-Agent-Session": session.json()["id"]}
        self.assertEqual(self.client.get(self.original_url, headers=scoped).status_code, 403)
        self.assertEqual(self.client.get(url, headers=scoped).status_code, 403)

        self.image.write_bytes(self.image.read_bytes() + b"changed")
        self.assertEqual(self.client.get(self.preview_url(480)).status_code, 409)

    def test_cache_does_not_follow_an_external_directory(self):
        width = self.preview_url()
        first = self.client.get(width)
        self.assertEqual(first.status_code, 200)
        cache = self.runs.output_root / ".card-previews"
        outside = cache.rename(self.runs.output_root.parent / "outside-cache")
        files = {path: path.read_bytes() for path in outside.rglob("*.webp")}
        try:
            cache.symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"Directory symlinks are unavailable: {error}")

        with patch.object(StudioArtifacts, "image", autospec=True, return_value=(self.image.read_bytes(), "image/png")) as read:
            response = self.client.get(width)
            read.assert_called_once()
            self.assertEqual(response.content, first.content)
        self.assertEqual({path: path.read_bytes() for path in outside.rglob("*.webp")}, files)

    def test_legacy_validation_uses_verified_artifact_without_rewriting_history(self):
        with self.db.session() as session:
            revision = session.get(ContentRevision, self.revision["id"])
            old_validation = {**revision.validation_json, "images": [
                {key: value for key, value in item.items() if key != "sha256"}
                for item in revision.validation_json["images"]
            ]}
            revision.validation_json = old_validation

        forged = self.preview_url().split("&checksum=")[0] + f"&checksum={'a' * 64}&width=96"
        self.assertEqual(self.client.get(forged).status_code, 409)
        self.assertEqual(self.client.get(self.preview_url()).status_code, 200)
        self.assertEqual(self.client.get(self.original_url).content, self.image.read_bytes())
        with self.db.session() as session:
            revision = session.get(ContentRevision, self.revision["id"])
            self.assertEqual(revision.validation_json, old_validation)

    def test_managed_validation_warms_the_first_card_at_two_widths(self):
        second = self.runs.create("review-2")
        finished = Event()
        writes = []
        save_preview = CardPreviewCache._write

        def save_and_notify(cache, path, preview):
            save_preview(cache, path, preview)
            writes.append(path)
            if len(writes) == 2:
                finished.set()

        with patch.object(CardPreviewCache, "_write", save_and_notify), TestClient(self.app) as client:
            accepted = client.post(f"/api/runs/{second.id}/execute", json={"expected_version": second.version})
            self.assertEqual(accepted.status_code, 202, accepted.text)
            self.assertTrue(finished.wait(10), "the managed executor never warmed the cover")
            self.assertTrue(all(path.is_file() for path in writes))
            self.assertEqual(len(set(writes)), 2)
            self.assertEqual(self.runs.get(second.id).status.value, "awaiting_approval")
            self.assertEqual(self.app.state.executor.queue_snapshot(second.id)["status"], "succeeded")


class CardPreviewEncodingTest(unittest.TestCase):
    def test_exif_orientation_and_no_cropping(self):
        source = BytesIO()
        exif = Image.Exif()
        exif[274] = 6
        Image.new("RGB", (200, 400), "red").save(source, "JPEG", exif=exif)
        with Image.open(BytesIO(_encode_webp(source.getvalue(), 96))) as preview:
            self.assertEqual(preview.size, (96, 48))
            self.assertNotIn(274, preview.getexif())

    def test_same_preview_concurrent_misses_encode_once(self):
        with TemporaryDirectory() as temporary:
            cache = CardPreviewCache(Path(temporary).resolve())
            source = BytesIO()
            Image.new("RGBA", (320, 480), (10, 20, 30, 60)).save(source, "PNG")
            with patch("creatoros.web.card_previews._encode_webp", wraps=_encode_webp) as encode:
                with ThreadPoolExecutor(max_workers=5) as pool:
                    workers = [pool.submit(cache.get, "run", "revision", 1, "digest", "checksum", "96", source.getvalue)
                               for _ in range(5)]
                    results = [worker.result(timeout=5) for worker in workers]
                encode.assert_called_once()
                self.assertEqual(len(set(results)), 1)
                self.assertFalse(list(cache.root.rglob("*.tmp")))
                with Image.open(BytesIO(results[0])) as preview:
                    self.assertEqual(preview.getpixel((0, 0))[3], 60)
