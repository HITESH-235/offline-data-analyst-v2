"""Decode request plans from raw JSON before FastAPI validates the body."""
from fastapi import HTTPException, Request
from fastapi.routing import APIRoute

from app.analysis.json_numbers import UnrepresentableJSONNumber, loads


class PlanRequest(Request):
    async def json(self):
        if not hasattr(self, '_plan_json'):
            try:
                self._plan_json = loads(await self.body())
            except UnrepresentableJSONNumber as error:
                raise HTTPException(status_code=400, detail=str(error)) from None
        return self._plan_json


class PlanJSONRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            return await handler(PlanRequest(request.scope, request.receive))

        return handle
