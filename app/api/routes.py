from fastapi import APIRouter

from app.api.v1 import health, offeders

api_router = APIRouter()
api_router.include_router(health.router, prefix="/health", tags=["health"])
api_router.include_router(offeders.router, prefix="/offeders", tags=["offeders"])
