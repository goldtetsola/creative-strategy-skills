"""Hash-bound, source-adjacent review records for reusable media captures."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import quote


SUFFIX = ".capture.json"
REFERENCE = "<!-- media-capture-reference:v1 -->"
IMAGE_PROMPT = Path(__file__).resolve().parent / "prompts" / "image.md"


def sha(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def contract(kind, mode, model, instructions):
    if not all(value.strip() for value in (kind, mode, model, instructions)):
        raise ValueError("Capture kind, mode, actual model identity and full prompt must be non-empty.")
    return {"kind": kind, "mode": mode, "model": model,
            "prompt_sha256": hashlib.sha256(instructions.encode("utf-8")).hexdigest()}


def same_file(first, second):
    return first.resolve() == second.resolve() or (
        first.exists() and second.exists() and first.samefile(second)
    )


def metadata_path(capture):
    return capture.with_name(capture.name + SUFFIX)


def protect(media, capture, protected=()):
    inputs = [media, *protected]
    metadata = metadata_path(capture)
    if any(same_file(capture, path) or same_file(metadata, path) for path in inputs) or same_file(metadata, capture):
        raise ValueError("Capture and review record must be separate from media, prompt and each other, including aliases.")


def _atomic(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                         prefix=".capture-record-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _write(path, record):
    _atomic(path, (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _read_record(capture):
    record = json.loads(metadata_path(capture).read_text(encoding="utf-8"))
    return record if isinstance(record, dict) else None


def normalize_ad_ids(ad_ids):
    """Normalize optional repeatable/comma-separated ad IDs to a deduplicated list of strings."""
    if not ad_ids:
        return []
    raw = [ad_ids] if isinstance(ad_ids, str) else list(ad_ids)
    out = []
    for item in raw:
        if item is None:
            continue
        for token in str(item).split(","):
            cleaned = token.strip()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def link_ad_ids(capture, ad_ids):
    """Merge additional ad_ids into an existing .capture.json record without altering hashes or review status."""
    clean_ids = normalize_ad_ids(ad_ids)
    if not clean_ids:
        return None
    try:
        record = _read_record(capture)
    except (OSError, ValueError):
        return None
    if record is None:
        return None
    merged = normalize_ad_ids([*(record.get("ad_ids") or ()), *clean_ids])
    if merged == (record.get("ad_ids") or []):
        return record
    record["ad_ids"] = merged
    _write(metadata_path(capture), record)
    return record


def register(media, capture, capture_contract, protected=(), content=None, origin="registered", ad_ids=None):
    """Record a pending capture, optionally before its atomic replacement.

    `origin` is "generated" only for fresh model output; anything else may be a correction and is held
    against automatic replacement until it is reviewed or the caller explicitly refreshes."""
    protect(media, capture, protected)
    body = capture.read_bytes() if content is None else content
    if not body.strip():
        raise ValueError("An empty capture cannot be registered.")
    if body.lstrip().startswith(REFERENCE.encode("utf-8")):
        raise ValueError("A reuse reference is not a full capture; review the linked canonical capture instead.")
    media_hash = sha(media)
    prior_ids = []
    try:
        existing = _read_record(capture)
        if isinstance(existing, dict) and existing.get("media_sha256") == media_hash:
            prior_ids = existing.get("ad_ids") or []
    except (OSError, ValueError):
        pass
    record = {"version": 1, "source": os.path.relpath(media.resolve(), capture.parent.resolve()),
              "media_sha256": media_hash, "capture": capture.name,
              "capture_sha256": hashlib.sha256(body).hexdigest(),
              "contract": capture_contract, "origin": origin, "reviewed": False}
    clean_ids = normalize_ad_ids([*prior_ids, *normalize_ad_ids(ad_ids)])
    if clean_ids:
        record["ad_ids"] = clean_ids
    _write(metadata_path(capture), record)
    return record


HELD = ("The requested capture holds reviewed text or text that may be a correction: it was reviewed under other "
        "settings, edited, registered and not yet reviewed, or has a missing, unreadable or invalid review record. "
        "Review it, register and accept it, explicitly replace it (video: --refresh), or choose a different output.")


def held_correction(capture):
    """True when existing capture text is saved work that a rerun must not replace without an explicit refresh.

    Missing or empty output, reuse pointers and unchanged model output awaiting review (a generated-origin record)
    are not held. Reviewed text, registered corrections and a missing, unreadable or malformed record hold it."""
    try:
        body = capture.read_bytes()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not body.strip() or body.lstrip().startswith(REFERENCE.encode("utf-8")):
        return False
    try:
        record = _read_record(capture)
    except (OSError, ValueError):
        return True
    if record is None or record.get("capture_sha256") != hashlib.sha256(body).hexdigest():
        return True
    return record.get("reviewed") is True or record.get("origin") != "generated"


def _matching(media_hash, capture, capture_contract):
    record = _read_record(capture)
    if (record is None or record.get("version") != 1 or record.get("capture") != capture.name
            or record.get("media_sha256") != media_hash or record.get("contract") != capture_contract
            or not isinstance(record.get("source"), str) or not record["source"]
            or not capture.is_file() or not capture.stat().st_size
            or record.get("capture_sha256") != sha(capture)):
        return None
    return record


def _reviewed(media_hash, capture, capture_contract):
    record = _matching(media_hash, capture, capture_contract)
    if record is not None and record.get("reviewed") is True and record.get("review_note", "").strip():
        return record
    return None


def accept(media, capture, capture_contract, review_note, protected=(), ad_ids=None):
    """The caller must first perform the existing source and coverage checks."""
    protect(media, capture, protected)
    if not review_note.strip():
        raise ValueError("Describe the source/coverage review before accepting a capture.")
    record = _matching(sha(media), capture, capture_contract)
    if record is None:
        raise ValueError("Capture or source changed, or no matching pending record exists; register and review the current capture first.")
    merged_ids = normalize_ad_ids([*(record.get("ad_ids") or ()), *normalize_ad_ids(ad_ids)])
    if merged_ids:
        record["ad_ids"] = merged_ids
    record.update(reviewed=True, review_note=review_note.strip())
    _write(metadata_path(capture), record)
    return record


def verify_capture_record(capture):
    """Verify a saved capture's sidecar by hash (survives deleted media downloads; catches tampering/swaps)."""
    capture = Path(capture)
    result = {
        "valid": False,
        "reviewed": False,
        "mode": "",
        "ad_ids": [],
        "media_sha256": "",
        "source_present": False,
        "reason": "",
    }
    if not capture.is_file() or not capture.stat().st_size:
        result["reason"] = "missing or empty capture file"
        return result
    try:
        record = _read_record(capture)
    except (OSError, ValueError):
        result["reason"] = "missing or unreadable .capture.json"
        return result
    if (
        record is None
        or record.get("version") != 1
        or record.get("capture") != capture.name
        or not isinstance(record.get("media_sha256"), str)
        or not record["media_sha256"].strip()
        or not isinstance(record.get("capture_sha256"), str)
        or not record["capture_sha256"].strip()
    ):
        result["reason"] = "incomplete .capture.json record"
        return result
    contract_data = record.get("contract")
    if isinstance(contract_data, dict):
        result["kind"] = str(contract_data.get("kind") or "").lower()
        result["mode"] = str(contract_data.get("mode") or "").lower()
    result["ad_ids"] = normalize_ad_ids(record.get("ad_ids"))
    result["media_sha256"] = record["media_sha256"].strip()
    if record["capture_sha256"].strip() != sha(capture):
        result["reason"] = "capture_sha256 mismatch (capture modified after recording)"
        return result
    raw_source = record.get("source")
    if isinstance(raw_source, str) and raw_source.strip():
        source_path = (capture.parent / raw_source).resolve()
        if source_path.is_file():
            result["source_present"] = True
            if sha(source_path) != result["media_sha256"]:
                result["reason"] = "media_sha256 mismatch (source file changed)"
                return result
    result["valid"] = True
    review_note = record.get("review_note")
    if record.get("reviewed") is True and isinstance(review_note, str) and review_note.strip():
        result["reviewed"] = True
    else:
        result["reason"] = "pending review"
    return result


def lookup(media, capture, capture_contract, reuse_root=None, protected=()):
    """Return a reviewed exact match; malformed or stale records are misses.

    A requested capture holding other saved text takes priority: lookup refuses instead of offering a twin."""
    protect(media, capture, protected)
    media_hash = sha(media)
    try:
        record = _reviewed(media_hash, capture, capture_contract)
    except (OSError, ValueError, TypeError, AttributeError):
        record = None
    if record is not None:
        return capture, record
    if held_correction(capture):
        raise ValueError(HELD)
    if reuse_root is not None:
        reuse_root = reuse_root.resolve()
        if not media.resolve().is_relative_to(reuse_root):
            raise ValueError("The reuse root must contain the requested media.")
        candidates = sorted(reuse_root.rglob("*" + SUFFIX))
    else:
        folders = {media.parent / "Analyses", capture.parent}
        candidates = sorted({path for folder in folders for path in folder.glob("*" + SUFFIX)
                             if path.resolve().is_relative_to(folder.resolve())})
    exact = metadata_path(capture)
    candidates = [path for path in candidates if path != exact]
    for metadata in candidates:
        if reuse_root is not None and not metadata.resolve().is_relative_to(reuse_root):
            continue
        candidate = metadata.with_name(metadata.name[:-len(SUFFIX)])
        try:
            protect(media, candidate, protected)
            record = _reviewed(media_hash, candidate, capture_contract)
            if record is not None:
                return candidate, record
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return None


def materialize(media, output, match, protected=()):
    """Keep same-folder text; cross-folder outputs point to the canonical capture."""
    source, record = match
    if output.resolve() == source.resolve():
        return output
    protect(media, output, (*protected, source, metadata_path(source)))
    content = source.read_bytes()
    if hashlib.sha256(content).hexdigest() != record["capture_sha256"] or sha(media) != record["media_sha256"]:
        raise ValueError("Reviewed capture or media changed during reuse; review the current files.")
    if output.parent.resolve() != source.parent.resolve():
        reference = quote(os.path.relpath(source.resolve(), output.parent.resolve()).replace(os.sep, "/"), safe="/")
        pointer = (
            f"{REFERENCE}\n# Reused capture reference\n\n"
            "This file is a pointer, not capture substance or a fresh source review.\n\n"
            f"It points to the capture version reviewed with SHA-256 `{record['capture_sha256']}`. "
            f"[Open the canonical capture]({reference}). Before relying on it, check that the canonical capture's SHA-256 "
            "still equals that value and its `.capture.json` record still says reviewed; otherwise treat it as pending. "
            "Read it and its linked coverage/exception records before analysis. "
            "Relative source and supplement links belong to that canonical capture's folder.\n"
        )
        _atomic(output, pointer.encode("utf-8"))
        metadata_path(output).unlink(missing_ok=True)
        return source
    copied = {**record, "capture": output.name,
              "source": os.path.relpath((source.parent / record["source"]).resolve(), output.parent.resolve())}
    _write(metadata_path(output), {**copied, "reviewed": False})
    _atomic(output, content)
    _write(metadata_path(output), copied)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__ + " Native image workflow; video uses analyze_video.py.")
    parser.add_argument("action", choices=("lookup", "register", "accept"))
    parser.add_argument("media", type=Path)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--model", required=True, help="Actual host/model identity used for native image capture")
    parser.add_argument("--prompt", type=Path, default=IMAGE_PROMPT)
    parser.add_argument("--reuse-root", type=Path)
    parser.add_argument("--review-note", default="")
    parser.add_argument("--ad-id", action="append", default=[], help="Platform ad ID(s) linked to this capture (repeatable or comma-separated)")
    args = parser.parse_args()
    try:
        capture_contract = contract("image", "image", args.model, args.prompt.read_text(encoding="utf-8"))
        protected = (args.prompt,)
        if args.action == "lookup":
            match = lookup(args.media, args.capture, capture_contract, args.reuse_root, protected)
            if match is None:
                parser.exit(1, "No reviewed matching capture.\n")
            path, record = match
            print(json.dumps({"capture_path": str(path.resolve()), **record}, ensure_ascii=False))
        elif args.action == "register":
            register(args.media, args.capture, capture_contract, protected, ad_ids=args.ad_id)
            print(f"Pending review: {args.capture}")
        else:
            accept(args.media, args.capture, capture_contract, args.review_note, protected, ad_ids=args.ad_id)
            print(f"Reviewed for reuse: {args.capture}")
    except (OSError, ValueError, TypeError, AttributeError) as error:
        parser.exit(2, f"Cannot use capture: {error}\n")


if __name__ == "__main__":
    main()
