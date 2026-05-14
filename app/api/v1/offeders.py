from math import ceil
from typing import Any

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg.rows import dict_row

from app.core.config import Settings, get_settings

router = APIRouter()


@router.get("")
def list_offeders(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=100),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    offset = (page - 1) * page_size

    try:
        with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute("select count(*) as total from api.offeders")
                total = int(cur.fetchone()["total"])

                cur.execute(
                    """
                    select *
                    from api.offeders
                    order by id
                    limit %s offset %s
                    """,
                    (page_size, offset),
                )
                items = cur.fetchall()
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc

    return {
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": ceil(total / page_size) if total else 0,
        "items": items,
    }
