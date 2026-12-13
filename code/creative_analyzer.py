"""Evidence-grounded copy, image, and video creative analysis."""

from __future__ import annotations

import base64
import json
import re
from io import BytesIO
from pathlib import Path
from typing import Any

from metrics import cta_per_100


def _ms_to_ts(ms: int | None) -> str:
    seconds = max(0, int(ms or 0)) / 1000
    minutes = int(seconds // 60)
    return f"{minutes:02d}:{seconds - minutes * 60:05.2f}".rstrip("0").rstrip(".")


def _window(start_ms: int, end_ms: int) -> str:
    return f"{_ms_to_ts(start_ms)}-{_ms_to_ts(end_ms)}"


class CreativeAnalyzer:
    def __init__(self, data, model_client, tracer=None):
        self.data = data
        self.model = model_client
        self.tracer = tracer
        self._frame_cache: dict[str, list[dict[str, Any]]] = {}
        self._visual_cache: dict[str, dict[str, Any]] = {}

    def analyze(self, evidence: dict[str, Any]) -> dict[str, Any]:
        request = evidence["request"]
        question = request.get("question") or ""
        as_of = request["as_of"]
        recommendations: list[dict[str, Any]] = []
        inspections: list[dict[str, Any]] = []
        peer_notes: list[dict[str, Any]] = []
        campaign_pairs = [p for p in evidence["pairs"] if p.get("ad_source") != "peer"]
        peer_pairs = [p for p in evidence["pairs"] if p.get("ad_source") == "peer"]
        ads_seen: dict[str, dict[str, Any]] = {}
        for pair in campaign_pairs + peer_pairs:
            ads_seen.setdefault(pair["ad_id"], pair)

        for pair in ads_seen.values():
            inspection = self._inspect_ad(pair)
            inspections.append(inspection)
            if inspection.get("ad_source") == "peer":
                peer_notes.append(inspection)

        flags = self._question_flags(question)
        visual_requested = self._visual_requested(question, flags)
        visual_inspections: list[dict[str, Any]] = []
        if visual_requested:
            selected = campaign_pairs + (peer_pairs if flags["wants_peer"] else [])
            seen_assets = set()
            for pair in selected:
                ad = pair.get("ad") or {}
                for media in _media_paths(ad.get("media_path")):
                    asset_key = (pair["ad_id"], media)
                    if asset_key in seen_assets or _kind(media) not in {"image", "video"}:
                        continue
                    seen_assets.add(asset_key)
                    visual = self._analyze_visual_asset(pair, media)
                    visual["related_segments"] = self._segment_summary(pair.get("segments") or [])
                    visual_inspections.append(visual)
                    recommendations.append(self._visual_record(visual))

        video_rec = self._video_opening_rec(campaign_pairs)
        if video_rec and (flags["wants_video"] or flags["wants_test"]):
            recommendations.append(video_rec)
        if flags["wants_copy"]:
            copy_rec = self._copy_rec(campaign_pairs)
            if copy_rec:
                recommendations.append(copy_rec)
        if flags["wants_peer"] and peer_notes:
            recommendations.append(self._peer_rec(peer_notes[0]))
        if flags["wants_new"] and not any(r.get("element") == "new creative brief" for r in recommendations):
            rec = self._new_creative_brief(campaign_pairs, visual_inspections)
            if rec:
                recommendations.append(rec)

        if self.tracer:
            self.tracer.step("creative_analyzer", "analyze", {
                "n_inspections": len(inspections),
                "n_visual_assets": len(visual_inspections),
                "visual_statuses": [v.get("analysis_status") for v in visual_inspections],
                "n_recommendations": len(recommendations),
            })
        return {
            "inspections": inspections,
            "visual_inspections": visual_inspections,
            "peer_notes": peer_notes,
            "recommendations": recommendations,
            "flags": {**flags, "visual_requested": visual_requested},
        }

    def _question_flags(self, question: str) -> dict[str, bool]:
        return {
            "wants_video": bool(re.search(r"\b(video|opening|timestamp|shot|playback|frame|scene)\b", question, re.I)),
            "wants_copy": bool(re.search(r"\b(copy|headline|cta|message|wording|sentence|instruction)\b", question, re.I)),
            "wants_peer": bool(re.search(r"\b(peer|competitor|benchmark|borrow)\b", question, re.I)),
            "wants_test": bool(re.search(r"(a/?b(?:\s+test)?|experiment|follow-up|controlled test|isolate)", question, re.I)),
            "wants_new": bool(re.search(r"\b(new creative|make a|create a|draft a creative)\b", question, re.I)),
        }

    def _visual_requested(self, question: str, flags: dict[str, bool]) -> bool:
        return flags["wants_new"] or flags["wants_test"] or bool(re.search(
            r"\b(creative|image|visual|photo|render|asset|video|scene|shot|frame|depict|show|opening)\b",
            question, re.I,
        ))

    def _inspect_ad(self, pair: dict[str, Any]) -> dict[str, Any]:
        ad = pair.get("ad") or {}
        media_paths = _media_paths(ad.get("media_path"))
        assets = []
        for media_path in media_paths:
            abs_path = self.data.media_abspath(media_path)
            exists = bool(abs_path and abs_path.is_file())
            assets.append({
                "media_path": media_path,
                "media_kind": _kind(media_path),
                "file_exists": exists,
                "image_meta": self._image_meta(abs_path) if exists and _kind(media_path) == "image" else None,
            })
        return {
            "ad_id": ad.get("ad_id") or pair.get("ad_id"),
            "ad_source": ad.get("ad_source"),
            "brand": ad.get("brand"),
            "cta": ad.get("cta"),
            "ad_copy": ad.get("ad_copy"),
            "media_path": media_paths[0] if media_paths else None,
            "media_paths": media_paths,
            "assets": assets,
            "segments": pair.get("segments") or [],
        }

    def _image_meta(self, path: Path) -> dict[str, Any] | None:
        try:
            from PIL import Image
            with Image.open(path) as img:
                return {"width": img.width, "height": img.height, "mode": img.mode}
        except Exception as exc:  # noqa: BLE001
            if self.tracer:
                self.tracer.fallback("image_metadata_unavailable", str(exc))
            return None

    def _analyze_visual_asset(self, pair: dict[str, Any], media_path: str) -> dict[str, Any]:
        ad = pair.get("ad") or {}
        cached = self._visual_cache.get(media_path)
        if cached is not None:
            cached = dict(cached)
            cached["ad_variant_id"] = pair.get("ad_id")
            cached["source_id"] = pair.get("ad_id")
            return cached
        path = self.data.media_abspath(media_path) if media_path else None
        record: dict[str, Any] = {
            "ad_variant_id": pair.get("ad_id"),
            "source_id": pair.get("ad_id"),
            "media_path": media_path,
            "media_kind": _kind(media_path),
            "analysis_status": "unavailable",
            "unavailable_reason": None,
            "frames": [],
            "visual_observations": [],
        }
        if not path or not path.is_file():
            record["unavailable_reason"] = "The referenced media asset is missing."
            self._visual_cache[media_path] = record
            return dict(record)

        frames = self._get_visual_inputs(path, pair.get("segments") or [])
        record["frames"] = [{"label": f["label"]} for f in frames]
        if not frames:
            record["unavailable_reason"] = "No representative image or video frames could be decoded."
        elif not self.model or not self.model.vision_enabled:
            record["unavailable_reason"] = "Vision model credentials are not configured; semantic visual analysis was not performed."
        else:
            prompt = (
                "Inspect the supplied actual image/video frames. Return JSON with an observations array of "
                "short, literal descriptions of clearly visible objects, product presentation, on-image text, "
                "and composition. Each item must include frame_label and observation. Use only what is plainly "
                "visible; mark illegible text as unreadable; do not infer performance, intent, or unseen scenes. "
                "If uncertain, omit the detail. The labels identify source timestamps."
            )
            raw = self.model.inspect_images(prompt, frames)
            try:
                parsed = json.loads(raw) if raw else None
            except (TypeError, json.JSONDecodeError):
                parsed = None
            observations = parsed.get("observations") if isinstance(parsed, dict) else None
            if isinstance(observations, list):
                clean = []
                labels = {f["label"] for f in frames}
                for item in observations:
                    if not isinstance(item, dict) or item.get("frame_label") not in labels:
                        continue
                    observation = item.get("observation")
                    if isinstance(observation, str) and observation.strip():
                        clean.append({"frame_label": item["frame_label"], "observation": observation.strip()[:300]})
                record["visual_observations"] = clean[:12]
                record["analysis_status"] = "analyzed" if clean else "unavailable"
                if not clean:
                    record["unavailable_reason"] = "The vision model returned no usable, timestamp-linked observations."
            else:
                record["unavailable_reason"] = "The vision model response was not valid structured observations."

        self._visual_cache[media_path] = record
        if self.tracer:
            self.tracer.step("creative_analyzer", "visual_asset", {
                "ad_id": pair.get("ad_id"), "media_path": media_path,
                "media_kind": record["media_kind"], "analysis_status": record["analysis_status"],
                "frame_labels": [f["label"] for f in record["frames"]],
                "observations": record["visual_observations"],
                "unavailable_reason": record["unavailable_reason"],
            })
        return dict(record)

    def _get_visual_inputs(self, path: Path, segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        key = str(path.resolve())
        if key in self._frame_cache:
            return self._frame_cache[key]
        frames: list[dict[str, Any]] = []
        try:
            from PIL import Image
            if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                with Image.open(path) as img:
                    img = img.convert("RGB")
                    img.thumbnail((1280, 1280))
                    buffer = BytesIO()
                    img.save(buffer, format="JPEG", quality=85)
                frames = [{"label": "image", "image_b64": base64.b64encode(buffer.getvalue()).decode("ascii"), "mime": "image/jpeg"}]
            elif path.suffix.lower() == ".mp4":
                frames = self._extract_video_frames(path, segments)
        except Exception as exc:  # noqa: BLE001
            if self.tracer:
                self.tracer.fallback("visual_frame_extraction_failed", {"path": str(path), "error": str(exc)})
        self._frame_cache[key] = frames
        return frames

    def _extract_video_frames(self, path: Path, segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        try:
            import cv2
            from PIL import Image
        except ImportError:
            if self.tracer:
                self.tracer.fallback("opencv_unavailable", "Install opencv-python-headless to extract video frames.")
            return []
        capture = cv2.VideoCapture(str(path))
        if not capture.isOpened():
            capture.release()
            return []
        fps = capture.get(cv2.CAP_PROP_FPS) or 0
        frame_count = capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        duration_ms = int(1000 * frame_count / fps) if fps > 0 else 0
        candidate_ms = [0]
        for segment in sorted(segments, key=lambda s: int(s.get("segment_start_ms") or 0)):
            start = int(segment.get("segment_start_ms") or 0)
            end = int(segment.get("segment_end_ms") or start)
            candidate_ms.append((start + end) // 2)
        if duration_ms:
            candidate_ms.extend([duration_ms // 3, (2 * duration_ms) // 3, max(0, duration_ms - 100)])
        targets = []
        for ms in candidate_ms:
            if ms not in targets and (not duration_ms or ms < duration_ms):
                targets.append(ms)
            if len(targets) >= 5:
                break
        frames = []
        for ms in targets:
            capture.set(cv2.CAP_PROP_POS_MSEC, ms)
            ok, bgr = capture.read()
            if not ok:
                continue
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            img = Image.fromarray(rgb)
            img.thumbnail((1280, 1280))
            buffer = BytesIO()
            img.save(buffer, format="JPEG", quality=82)
            frames.append({"label": _ms_to_ts(ms), "image_b64": base64.b64encode(buffer.getvalue()).decode("ascii"), "mime": "image/jpeg"})
        capture.release()
        return frames

    def _visual_record(self, visual: dict[str, Any]) -> dict[str, Any]:
        status = visual.get("analysis_status")
        if status == "analyzed":
            change = "Visual observations are recorded as descriptive context; performance conclusions must come from outcome reports."
        else:
            change = f"Visual analysis unavailable: {visual.get('unavailable_reason') or 'no usable visual evidence' } No visual content claim was made."
        record = {
            "ad_variant_id": visual.get("ad_variant_id"),
            "element": visual.get("media_kind") or "visual asset",
            "analysis_status": status,
            "proposed_change": change,
            "reference": visual.get("media_path"),
            "source_id": visual.get("source_id"),
        }
        if visual.get("visual_observations"):
            record["visual_observations"] = visual["visual_observations"]
        if visual.get("frames"):
            record["frames"] = visual["frames"]
        if visual.get("related_segments"):
            record["related_segments"] = visual["related_segments"]
        return record

    def _video_opening_rec(self, pairs: list[dict[str, Any]]) -> dict[str, Any] | None:
        best = None
        for pair in pairs:
            segments = pair.get("segments") or []
            if len(segments) < 2:
                continue
            opening = min(segments, key=lambda s: int(s.get("segment_start_ms") or 0))
            ranked = [(cta_per_100(s.get("cta_clicks"), s.get("playbacks_at_start")), s) for s in segments]
            ranked = [(rate, seg) for rate, seg in ranked if rate is not None]
            if not ranked:
                continue
            rate, top = max(ranked, key=lambda item: item[0])
            opening_rate = cta_per_100(opening.get("cta_clicks"), opening.get("playbacks_at_start"))
            if top is opening or opening_rate is None or rate <= opening_rate:
                continue
            candidate = {
                "ad_variant_id": pair["ad_id"], "element": "video opening test",
                "reference": _window(int(top["segment_start_ms"]), int(top["segment_end_ms"])),
                "proposed_change": f"Test opening with the {_window(int(top['segment_start_ms']), int(top['segment_end_ms']))} interval against the current opening.",
                "reason": f"The supplied segment report recorded {top.get('cta_clicks')} CTA clicks from {top.get('playbacks_at_start')} playbacks ({rate} per 100), compared with {opening_rate} per 100 in the opening segment. This is engagement evidence, not qualifying-outcome evidence.",
                "source_id": top.get("segment_report_id"),
                "delivery_id": (pair.get("delivery") or {}).get("delivery_id"),
                "cta_density": rate,
            }
            if best is None or rate > best["cta_density"]:
                best = candidate
        return best

    def _copy_rec(self, pairs: list[dict[str, Any]]) -> dict[str, Any] | None:
        pair = next((p for p in pairs if p.get("eligible_scope") and p.get("meets_limit") is True and (p.get("ad") or {}).get("ad_copy")), None)
        pair = pair or next((p for p in pairs if (p.get("ad") or {}).get("ad_copy")), None)
        if not pair:
            return None
        ad = pair.get("ad") or {}
        return {
            "ad_variant_id": pair["ad_id"], "element": "copy test",
            "reference": ad.get("ad_copy"),
            "proposed_change": "Test one wording change against the supplied current copy; keep the offer, CTA, audience, and placement fixed unless the request identifies a different single variable.",
            "reason": "The existing copy is the documented control. The specific treatment wording requires client approval.",
            "source_id": pair["ad_id"],
        }

    def _peer_rec(self, peer: dict[str, Any]) -> dict[str, Any]:
        return {
            "ad_variant_id": None, "element": "peer creative reference",
            "proposed_change": "Use the peer execution only as an idea for a controlled test; do not copy an offer or claim unless it is approved for the client.",
            "reference": peer.get("ad_copy") or peer.get("media_path"),
            "reason": "Peer creative is inspiration, not a performance benchmark unless goal, audience, and window are comparable.",
            "source_id": peer.get("ad_id"),
        }

    def _new_creative_brief(self, pairs: list[dict[str, Any]], visual: list[dict[str, Any]]) -> dict[str, Any] | None:
        pair = next((p for p in pairs if p.get("eligible_scope") and p.get("meets_limit") is True), None)
        if not pair:
            return None
        ad = pair.get("ad") or {}
        visual_by_ad = {v.get("ad_variant_id"): v for v in visual}
        inspected = visual_by_ad.get(pair["ad_id"], {})
        observed = inspected.get("visual_observations") or []
        scene = "; ".join(o["observation"] for o in observed[:3]) if observed else None
        brief = ["Base the new asset on the qualifying action and current approved offer."]
        if scene:
            brief.append(f"Use observed visual cues as reference only: {scene}.")
        else:
            brief.append("A specific image/video scene cannot be specified because semantic visual inspection is unavailable.")
        if ad.get("ad_copy"):
            brief.append(f"Use current copy as the control: {ad['ad_copy'][:220]}")
        if ad.get("cta"):
            brief.append(f"Keep the recorded CTA: {ad['cta']}.")
        return {
            "ad_variant_id": None, "element": "new creative brief",
            "analysis_status": inspected.get("analysis_status", "unavailable"),
            "proposed_change": " ".join(brief), "reference": (_media_paths(ad.get("media_path")) or [None])[0],
            "source_id": pair["ad_id"],
        }

    @staticmethod
    def _segment_summary(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: s.get(k) for k in ("segment_report_id", "segment_start_ms", "segment_end_ms", "playbacks_at_start", "cta_clicks")}
                for s in segments[:8]]


def _kind(media_path: str) -> str:
    path = (media_path or "").lower()
    if path.endswith(".mp4"):
        return "video"
    if path.endswith((".jpg", ".jpeg", ".png", ".webp")):
        return "image"
    return "text"


def _media_paths(media_path: Any) -> list[str]:
    if not media_path:
        return []
    if isinstance(media_path, (list, tuple)):
        values = media_path
    else:
        values = str(media_path).replace("\r", "\n").split("\n")
    return [str(value).strip() for value in values if str(value).strip()]
