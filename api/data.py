import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from frontdesk import dataops
from frontdesk.api.deps import company_admin, get_session
from frontdesk.db.models import User
from frontdesk.security import audit

router = APIRouter(prefix="/api/company", tags=["data"])


class DeleteIn(BaseModel):
    confirm: str = Field(max_length=400)


@router.get("/export")
def export(request: Request, admin: User = Depends(company_admin), s: Session = Depends(get_session)):
    data = dataops.export_company(s, admin.company)
    audit.record(s, "company.export", request=request, user=admin)
    s.commit()
    name = re.sub(r"[^a-z0-9]+", "-", admin.company.name.lower()).strip("-") or "company"
    return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="{name}-export.json"'})


@router.get("/delete-data/phrase")
def phrase(admin: User = Depends(company_admin)):
    return {"phrase": dataops.confirmation_phrase(admin.company)}


@router.post("/delete-data")
def delete_data(b: DeleteIn, request: Request, admin: User = Depends(company_admin), s: Session = Depends(get_session)):
    if b.confirm != dataops.confirmation_phrase(admin.company):
        raise HTTPException(400, "Confirmation text does not match.")
    receipt = dataops.wipe_company(s, admin.company)
    audit.record(s, "company.data_deleted", request=request, user=admin, target=f"{sum(receipt['deleted_rows'].values())} rows")
    s.commit()
    return receipt
