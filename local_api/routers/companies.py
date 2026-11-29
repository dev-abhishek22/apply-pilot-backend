from __future__ import annotations

import csv
import io
import unicodedata
from collections.abc import Iterable

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import current_user
from ..models import TargetCompany, User
from ..schemas import (
    CompanyCreate,
    CompanyImportRead,
    CompanyRead,
    PaginatedResponse,
)


router = APIRouter(prefix="/v1/companies", tags=["companies"])

MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_IMPORT_ROWS = 5_000
_COMPANY_HEADERS = ("company name", "company", "name")


def normalize_company_name(value: str) -> str:
    """Create a stable, user-scoped key without changing the display name."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.casefold().replace("&", " and ")
    return " ".join(
        "".join(char if char.isalnum() else " " for char in text).split()
    )


def parse_company_csv(
    content: bytes,
    *,
    max_rows: int = MAX_IMPORT_ROWS,
) -> list[str]:
    if len(content) > MAX_CSV_BYTES:
        raise ValueError("CSV file is larger than 2 MB")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("CSV must be UTF-8 encoded") from exc

    reader = csv.DictReader(io.StringIO(text, newline=""))
    if not reader.fieldnames:
        raise ValueError("CSV is missing a header row")
    header_by_key = {
        " ".join(str(header or "").strip().casefold().replace("_", " ").split()): header
        for header in reader.fieldnames
    }
    company_header = next(
        (header_by_key[key] for key in _COMPANY_HEADERS if key in header_by_key),
        None,
    )
    if company_header is None:
        raise ValueError("CSV needs a Company Name column")

    names: list[str] = []
    for row_number, row in enumerate(reader, start=2):
        if row_number - 1 > max_rows:
            raise ValueError(f"CSV cannot contain more than {max_rows} data rows")
        name = " ".join(str(row.get(company_header) or "").split())
        if not name:
            continue
        if len(name) > 255:
            raise ValueError(
                f"Company name on row {row_number} is longer than 255 characters"
            )
        normalized = normalize_company_name(name)
        if len(normalized) > 255:
            raise ValueError(
                f"Company name on row {row_number} is too long after normalization"
            )
        if normalized:
            names.append(name)
    if not names:
        raise ValueError("CSV does not contain any company names")
    return names


def import_company_names(
    db: Session,
    user_id: int,
    names: Iterable[str],
    *,
    source: str = "catalog",
) -> dict[str, int]:
    prepared: list[tuple[str, str]] = []
    seen: set[str] = set()
    skipped_count = 0
    for value in names:
        name = " ".join(str(value or "").split())
        normalized = normalize_company_name(name)
        if (
            not name
            or not normalized
            or len(name) > 255
            or len(normalized) > 255
            or normalized in seen
        ):
            skipped_count += 1
            continue
        seen.add(normalized)
        prepared.append((name, normalized))

    existing = set()
    if prepared:
        existing = set(
            db.scalars(
                select(TargetCompany.normalized_name).where(
                    TargetCompany.user_id == user_id,
                    TargetCompany.normalized_name.in_(
                        [normalized for _, normalized in prepared]
                    ),
                )
            ).all()
        )

    imported_count = 0
    for name, normalized in prepared:
        if normalized in existing:
            skipped_count += 1
            continue
        db.add(
            TargetCompany(
                user_id=user_id,
                name=name,
                normalized_name=normalized,
                source=source,
            )
        )
        imported_count += 1
    db.flush()
    total = int(
        db.scalar(
            select(func.count(TargetCompany.id)).where(
                TargetCompany.user_id == user_id
            )
        )
        or 0
    )
    return {
        "imported_count": imported_count,
        "skipped_count": skipped_count,
        "total": total,
    }


@router.get("", response_model=PaginatedResponse[CompanyRead])
def list_companies(
    q: str | None = Query(default=None, max_length=255),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    conditions = [TargetCompany.user_id == user.id]
    if q and (normalized_query := normalize_company_name(q)):
        conditions.append(
            TargetCompany.normalized_name.contains(normalized_query)
        )
    total = int(
        db.scalar(select(func.count(TargetCompany.id)).where(*conditions)) or 0
    )
    items = db.scalars(
        select(TargetCompany)
        .where(*conditions)
        .order_by(TargetCompany.name.asc(), TargetCompany.id.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": (total + page_size - 1) // page_size,
    }


@router.post("", response_model=CompanyRead, status_code=201)
def create_company(
    payload: CompanyCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    normalized = normalize_company_name(payload.name)
    if not normalized:
        raise HTTPException(status_code=400, detail="Company name is invalid")
    if len(normalized) > 255:
        raise HTTPException(
            status_code=400,
            detail="Company name is too long after normalization",
        )
    existing = db.scalar(
        select(TargetCompany).where(
            TargetCompany.user_id == user.id,
            TargetCompany.normalized_name == normalized,
        )
    )
    if existing is not None:
        return existing

    company = TargetCompany(
        user_id=user.id,
        name=payload.name,
        normalized_name=normalized,
        source="custom",
        website=payload.website,
    )
    db.add(company)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        company = db.scalar(
            select(TargetCompany).where(
                TargetCompany.user_id == user.id,
                TargetCompany.normalized_name == normalized,
            )
        )
        if company is None:
            raise
    else:
        db.refresh(company)
    return company


@router.delete("/{company_id}", status_code=204)
def delete_company(
    company_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> Response:
    company = db.scalar(
        select(TargetCompany).where(
            TargetCompany.id == company_id,
            TargetCompany.user_id == user.id,
        )
    )
    if company is None:
        raise HTTPException(status_code=404, detail="Company not found")
    db.delete(company)
    db.commit()
    return Response(status_code=204)


@router.post("/import", response_model=CompanyImportRead)
async def import_companies(
    file: UploadFile = File(...),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    content = await file.read(MAX_CSV_BYTES + 1)
    try:
        names = parse_company_csv(content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result = import_company_names(db, user.id, names, source="catalog")
    db.commit()
    return result
