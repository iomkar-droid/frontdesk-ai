"""Upload several files, or a zip of files, in one go."""
import io
import zipfile

from sqlalchemy.orm import Session

from frontdesk import agent, store
from frontdesk.settings import get_settings


def _base(name: str) -> str:
    return (name or "upload").replace("\\", "/").split("/")[-1]


def _hidden(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    return parts[0] == "__MACOSX" or any(p.startswith(".") for p in parts)


def _one(s: Session, company, name: str, data: bytes) -> dict:
    limit = get_settings().max_upload_mb * 1024 * 1024
    if len(data) > limit:
        return {"name": name, "status": "error", "detail": f"Larger than {get_settings().max_upload_mb} MB."}
    try:
        agent.add_document(s, company, name, agent.extract_text(name, data))
    except store.IndexMismatch:
        raise
    except ValueError as e:
        return {"name": name, "status": "error", "detail": str(e)}
    except Exception:
        return {"name": name, "status": "error", "detail": "Could not read this file."}
    return {"name": name, "status": "added", "detail": ""}


def ingest(s: Session, company, filename: str, data: bytes) -> list[dict]:
    """One result per file. A zip is opened (limits: file count, total size, no nested zips, hidden files skipped)."""
    name, st = _base(filename), get_settings()
    if not name.lower().endswith(".zip"):
        return [_one(s, company, name, data)]
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return [{"name": name, "status": "error", "detail": "Not a valid zip file."}]
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if len(infos) > st.max_bulk_files * 4:
        return [{"name": name, "status": "error", "detail": f"Too many files in the zip (max {st.max_bulk_files * 4})."}]
    out, budget, per_file = [], st.max_zip_mb * 1024 * 1024, st.max_upload_mb * 1024 * 1024
    for info in infos:
        inner = _base(info.filename)
        label = f"{name}/{inner}"
        if _hidden(info.filename) or inner.lower().endswith(".zip") or not inner.lower().endswith(agent.ALLOWED_EXT):
            out.append({"name": label, "status": "skipped", "detail": "Hidden, nested zip or unsupported type."})
            continue
        if info.file_size > per_file:
            out.append({"name": label, "status": "error", "detail": f"Larger than {st.max_upload_mb} MB."})
            continue
        with zf.open(info) as f:
            blob = f.read(per_file + 1)                       # real size is enforced here, not the size the zip claims
        budget -= len(blob)
        if budget < 0:
            out.append({"name": label, "status": "error", "detail": "Zip is larger than the total limit. Stopped here."})
            break
        r = _one(s, company, inner, blob)
        out.append({**r, "name": label})
    return out
