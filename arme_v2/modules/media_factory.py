"""Module 9 — Ambient Loop Builder and Shorts Composer.

Ambient loops default to plan/dry-run. Local FFmpeg stream-copy runs only when
explicitly requested, ffmpeg is on PATH, and the source file exists.
Shorts scripts are template-first, optionally LLM-assisted under the spend cap,
always Red Team audited, and tagged with a tracked /go/{slug} UTM URL.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from ..config import Settings
from ..db import Database, utc_now
from ..logging_utils import get_logger
from .affiliate import AffiliateService, is_valid_slug
from .catalogs import CatalogService
from .crew import BANNED_PHRASES, FTC_DISCLOSURE_TEXT, CrewService
from .distribution import build_utm_url
from .niche_builder import NicheBuilderService

log = get_logger("arme_v2.media_factory")

SHORTS_SOURCE_KINDS = ("guide", "storefront", "catalog")


def build_ambient_ffmpeg_command(source_path: str, duration_seconds: int, output_path: str) -> list[str]:
    duration = max(1, int(duration_seconds or 3600))
    return [
        "ffmpeg",
        "-y",
        "-stream_loop",
        "-1",
        "-i",
        str(source_path),
        "-c",
        "copy",
        "-t",
        str(duration),
        str(output_path),
    ]


def _valid_cta_path(path: str) -> str:
    cleaned = (path or "").strip()
    if cleaned.startswith("/go/") or cleaned.startswith("/guides/"):
        slug = cleaned.split("/", 2)[-1]
        if is_valid_slug(slug):
            return cleaned
    raise ValueError("cta_path must be /go/{slug} or /guides/{slug}")


class MediaFactoryService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        affiliate: AffiliateService,
        crew: CrewService,
        niche_builder: NicheBuilderService,
        catalogs: CatalogService,
        llm_hook: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.affiliate = affiliate
        self.crew = crew
        self.niche_builder = niche_builder
        self.catalogs = catalogs
        self.llm_hook = llm_hook
        self.media_dir = Path(settings.data_dir) / "media"
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def create_ambient_loop(
        self,
        title: str,
        source_path: str = "",
        manifest: dict[str, Any] | None = None,
        target_duration_seconds: int = 3600,
        description: str = "",
        tags: list[str] | None = None,
        cta_path: str = "",
    ) -> dict[str, Any]:
        cleaned_title = (title or "").strip()
        if not cleaned_title:
            raise ValueError("title is required")
        duration = int(target_duration_seconds or 3600)
        if duration < 1 or duration > 86400:
            raise ValueError("target_duration_seconds must be between 1 and 86400")
        resolved_source = self._resolve_source(source_path, manifest)
        cta = _valid_cta_path(cta_path or "/go/jobber")
        output_path = str(self.media_dir / f"ambient-{utc_now().replace(':', '').replace('.', '')}.mp4")
        command = build_ambient_ffmpeg_command(resolved_source, duration, output_path)
        now = utc_now()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO media_jobs
                    (kind, title, description, tags_json, source_path, manifest_json,
                     target_duration_seconds, cta_path, utm_url, status, dry_run,
                     ffmpeg_command, output_path, error, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'planned', 1, ?, ?, '', ?, ?)
                """,
                (
                    "ambient_loop",
                    cleaned_title[:200],
                    (description or "").strip()[:2000],
                    json.dumps(tags or []),
                    resolved_source,
                    json.dumps(manifest or {}),
                    duration,
                    cta,
                    "",
                    json.dumps(command),
                    output_path,
                    now,
                    now,
                ),
            )
            job_id = int(cur.lastrowid)
        job = self.get_job(job_id)
        self.crew.cortex.remember("media_factory", f"ambient:{job_id}", json.dumps({"title": cleaned_title}), "planned")
        return {"job": job, "executed": False}

    def execute_job(self, job_id: int, dry_run: bool = True) -> dict[str, Any]:
        job = self.get_job(job_id)
        if not job:
            raise KeyError(f"Media job {job_id} not found")
        if job["kind"] != "ambient_loop":
            raise ValueError("Only ambient loop jobs can be executed locally")
        if dry_run:
            self._update_job(job_id, status="dry_run", dry_run=1, error="")
            return {"job": self.get_job(job_id), "executed": False, "reason": "dry_run"}

        source = Path(job["source_path"])
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            self._update_job(job_id, status="planned", dry_run=1, error="ffmpeg is not installed")
            return {"job": self.get_job(job_id), "executed": False, "reason": "ffmpeg_missing"}
        if not source.is_file():
            self._update_job(job_id, status="failed", dry_run=0, error="source file is missing")
            return {"job": self.get_job(job_id), "executed": False, "reason": "source_missing"}

        command = json.loads(job["ffmpeg_command"]) if isinstance(job["ffmpeg_command"], str) else job["ffmpeg_command"]
        Path(job["output_path"]).parent.mkdir(parents=True, exist_ok=True)
        try:
            completed = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception as exc:
            self._update_job(job_id, status="failed", dry_run=0, error=str(exc)[:300])
            return {"job": self.get_job(job_id), "executed": False, "reason": "ffmpeg_error"}
        if int(getattr(completed, "returncode", 1)) != 0:
            err = (getattr(completed, "stderr", "") or "ffmpeg failed")[:300]
            self._update_job(job_id, status="failed", dry_run=0, error=err)
            return {"job": self.get_job(job_id), "executed": False, "reason": "ffmpeg_failed"}
        self._update_job(job_id, status="completed", dry_run=0, error="")
        return {"job": self.get_job(job_id), "executed": True}

    def compose_shorts(
        self,
        source_kind: str,
        source_id: str,
        affiliate_slug: str,
        utm_source: str = "youtube",
        utm_medium: str = "shorts",
        utm_campaign: str = "",
        utm_content: str = "",
    ) -> dict[str, Any]:
        kind = (source_kind or "").strip().lower()
        if kind not in SHORTS_SOURCE_KINDS:
            raise ValueError("source_kind must be 'guide', 'storefront', or 'catalog'")
        slug = (affiliate_slug or "").strip().lower()
        if not is_valid_slug(slug):
            raise ValueError("affiliate_slug is required")
        link = self.affiliate.get_link(slug)
        if not link:
            raise KeyError(f"Affiliate link '{slug}' not found")

        source = self._load_source(kind, str(source_id))
        campaign = (utm_campaign or f"{kind}-{source['id']}").strip()[:120]
        utm_url = build_utm_url(
            self.settings.public_base_url,
            f"/go/{slug}",
            utm_source=utm_source or "youtube",
            utm_medium=utm_medium or "shorts",
            utm_campaign=campaign,
            utm_content=utm_content or kind,
        )
        generation = "template"
        drafted = self._template_shorts(source, utm_url, slug)
        if self.llm_hook is not None:
            try:
                candidate = self.llm_hook({"source": source, "utm_url": utm_url, "affiliate_slug": slug})
                if candidate and candidate.get("script"):
                    drafted = candidate
                    generation = "llm"
                else:
                    generation = "llm_fallback_template"
            except Exception as exc:
                generation = "llm_fallback_template"
                log.warning("Shorts LLM hook failed; using template", extra={"extra_fields": {"error": str(exc)}})

        audit = self.audit_shorts(drafted, utm_url, slug)
        now = utc_now()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO shorts_scripts
                    (source_kind, source_id, title, script, storyboard_json, captions_json,
                     cta_overlay, utm_url, affiliate_slug, generation, red_team_passed,
                     red_team_notes, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    kind,
                    str(source["id"]),
                    source["title"][:200],
                    drafted.get("script") or "",
                    json.dumps(drafted.get("storyboard") or []),
                    json.dumps(drafted.get("captions") or []),
                    drafted.get("cta_overlay") or "",
                    utm_url,
                    slug,
                    generation,
                    1 if audit["passed"] else 0,
                    json.dumps(audit),
                    "audited" if audit["passed"] else "red_team_failed",
                    now,
                ),
            )
            short_id = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO media_jobs
                    (kind, title, description, tags_json, source_path, manifest_json,
                     target_duration_seconds, cta_path, utm_url, status, dry_run,
                     ffmpeg_command, output_path, red_team_passed, red_team_notes,
                     error, created_at, updated_at)
                VALUES ('shorts', ?, ?, '[]', ?, ?, 30, ?, ?, ?, 1, '[]', '', ?, ?, '', ?, ?)
                """,
                (
                    source["title"][:200],
                    (drafted.get("script") or "")[:2000],
                    str(source["id"]),
                    json.dumps({"short_id": short_id}),
                    f"/go/{slug}",
                    utm_url,
                    "audited" if audit["passed"] else "red_team_failed",
                    1 if audit["passed"] else 0,
                    json.dumps(audit),
                    now,
                    now,
                ),
            )
        short = self.get_short(short_id)
        self.crew.cortex.remember(
            "shorts_composer",
            f"shorts:{short_id}",
            json.dumps({"passed": audit["passed"], "generation": generation}),
            "audited" if audit["passed"] else "red_team_failed",
        )
        return {"short": short, "red_team": audit, "utm_url": utm_url, "generation": generation}

    def audit_shorts(self, drafted: dict[str, Any], utm_url: str, slug: str) -> dict[str, Any]:
        script = str(drafted.get("script") or "")
        captions = drafted.get("captions") or []
        overlay = str(drafted.get("cta_overlay") or "")
        storyboard = drafted.get("storyboard") or []
        blob = " ".join(
            [script, overlay, " ".join(str(c) for c in captions), json.dumps(storyboard)]
        ).lower()
        checks: dict[str, dict[str, Any]] = {}
        hits = [p for p in BANNED_PHRASES if p in blob]
        checks["no_hype_or_income_claims"] = {
            "passed": not hits,
            "detail": "No banned phrases" if not hits else "Banned/hype phrases found: " + ", ".join(hits),
        }
        disclosure_ok = "affiliate" in blob and ("commission" in blob or "disclosure" in blob)
        checks["ftc_disclosure"] = {
            "passed": disclosure_ok,
            "detail": "Affiliate disclosure present" if disclosure_ok else "Missing affiliate disclosure",
        }
        link_ok = f"/go/{slug}" in (utm_url or "") and (f"/go/{slug}" in script or f"/go/{slug}" in overlay or utm_url in script)
        checks["tracked_go_link"] = {
            "passed": bool(link_ok),
            "detail": "Tracked /go/{slug} UTM URL present" if link_ok else "Missing tracked /go/{slug} CTA",
        }
        checks["captions_and_storyboard"] = {
            "passed": bool(captions) and bool(storyboard) and bool(overlay.strip()),
            "detail": "Captions, storyboard, and CTA overlay present"
            if captions and storyboard and overlay.strip()
            else "Shorts need captions, a storyboard, and a CTA overlay",
        }
        passed = all(c["passed"] for c in checks.values())
        return {"passed": passed, "checks": checks}

    def list_jobs(self, kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            if kind:
                rows = conn.execute(
                    "SELECT * FROM media_jobs WHERE kind = ? ORDER BY id DESC LIMIT ?",
                    (kind, max(1, min(int(limit), 200))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM media_jobs ORDER BY id DESC LIMIT ?",
                    (max(1, min(int(limit), 200)),),
                ).fetchall()
        return [self._job_row(r) for r in rows]

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM media_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return self._job_row(row) if row else None

    def list_shorts(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM shorts_scripts ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        return [self._short_row(r) for r in rows]

    def get_short(self, short_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM shorts_scripts WHERE id = ?", (int(short_id),)).fetchone()
        return self._short_row(row) if row else None

    def status(self) -> dict[str, Any]:
        with self.db.session() as conn:
            jobs = int(conn.execute("SELECT COUNT(*) FROM media_jobs").fetchone()[0])
            shorts = int(conn.execute("SELECT COUNT(*) FROM shorts_scripts").fetchone()[0])
        return {
            "module": "media_factory",
            "healthy": True,
            "ffmpeg_available": bool(shutil.which("ffmpeg")),
            "jobs_total": jobs,
            "shorts_total": shorts,
        }

    def _template_shorts(self, source: dict[str, Any], utm_url: str, slug: str) -> dict[str, Any]:
        title = source.get("title") or "Practical comparison"
        summary = source.get("summary") or "A straightforward overview for local service businesses."
        captions = [
            f"{title}",
            "Compare the options before you buy.",
            "Affiliate disclosure on screen.",
        ]
        overlay = f"Read more: {utm_url}"
        script = (
            f"{title}. {summary} "
            f"This short points to the tracked link {utm_url}. "
            f"{FTC_DISCLOSURE_TEXT} "
            "This is a draft storyboard for operator review."
        )
        storyboard = [
            {"scene": 1, "seconds": 4, "caption": captions[0], "visual": "Title card"},
            {"scene": 2, "seconds": 8, "caption": captions[1], "visual": "Key comparison points"},
            {"scene": 3, "seconds": 6, "caption": captions[2], "visual": overlay},
        ]
        return {
            "script": script,
            "storyboard": storyboard,
            "captions": captions,
            "cta_overlay": overlay,
        }

    def _load_source(self, kind: str, source_id: str) -> dict[str, Any]:
        if kind == "guide":
            if not is_valid_slug(source_id):
                raise KeyError("Guide not found")
            guide = self.affiliate.get_guide(source_id)
            if not guide:
                raise KeyError(f"Guide '{source_id}' not found")
            if guide["status"] != "published":
                raise PermissionError(f"Guide '{source_id}' is not published")
            return {
                "id": guide["slug"],
                "title": guide["title"],
                "summary": guide.get("summary") or "",
            }
        if kind == "storefront":
            shop = self.niche_builder.get_storefront(source_id)
            if not shop:
                raise KeyError(f"Storefront '{source_id}' not found")
            if shop.get("status") != "published":
                raise PermissionError(f"Storefront '{source_id}' is not published")
            return {
                "id": shop["slug"],
                "title": shop.get("title") or shop["slug"],
                "summary": shop.get("subtitle") or shop.get("niche") or "",
            }
        # catalog
        try:
            catalog_id = int(source_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("catalog source_id must be a catalog id") from exc
        catalog = self.catalogs.get_catalog(catalog_id)
        if not catalog:
            raise KeyError(f"Catalog {catalog_id} not found")
        items = self.catalogs.list_items(catalog_id)
        first = items[0]["name"] if items else catalog["name"]
        return {
            "id": str(catalog_id),
            "title": catalog["name"],
            "summary": f"Catalog highlight: {first}",
        }

    def _resolve_source(self, source_path: str, manifest: dict[str, Any] | None) -> str:
        path = (source_path or "").strip()
        if not path and manifest:
            clips = manifest.get("clips") or manifest.get("sources") or []
            if isinstance(clips, list) and clips:
                first = clips[0]
                path = str(first.get("path") if isinstance(first, dict) else first)
            elif manifest.get("source_path"):
                path = str(manifest.get("source_path"))
        if not path:
            raise ValueError("source_path or manifest with a clip path is required")
        if "://" in path or path.startswith("http"):
            raise ValueError("Ambient loops only accept local file paths")
        return path

    def _update_job(self, job_id: int, **fields: Any) -> None:
        mapping = {
            "status": "status",
            "dry_run": "dry_run",
            "error": "error",
        }
        updates = {mapping[k]: v for k, v in fields.items() if k in mapping}
        updates["updated_at"] = utc_now()
        sets = ", ".join(f"{k} = ?" for k in updates)
        with self.db.session() as conn:
            conn.execute(f"UPDATE media_jobs SET {sets} WHERE id = ?", (*updates.values(), int(job_id)))

    @staticmethod
    def _job_row(row: Any) -> dict[str, Any]:
        item = dict(row)
        item["dry_run"] = bool(item.get("dry_run"))
        item["red_team_passed"] = bool(item.get("red_team_passed"))
        try:
            item["tags"] = json.loads(item.get("tags_json") or "[]")
        except json.JSONDecodeError:
            item["tags"] = []
        raw_cmd = item.get("ffmpeg_command") or "[]"
        try:
            parsed = json.loads(raw_cmd) if isinstance(raw_cmd, str) else raw_cmd
        except json.JSONDecodeError:
            parsed = raw_cmd
        item["ffmpeg_command"] = parsed
        return item

    @staticmethod
    def _short_row(row: Any) -> dict[str, Any]:
        item = dict(row)
        item["red_team_passed"] = bool(item.get("red_team_passed"))
        try:
            item["storyboard"] = json.loads(item.pop("storyboard_json") or "[]")
        except json.JSONDecodeError:
            item["storyboard"] = []
        try:
            item["captions"] = json.loads(item.pop("captions_json") or "[]")
        except json.JSONDecodeError:
            item["captions"] = []
        return item
