"""Validate numeric tokens before a plan can use FastAPI's decoded body."""
import json

from fastapi import HTTPException, Request

from app.analysis.json_numbers import UnrepresentableJSONNumber, loads


async def validate_plan_numbers(request: Request):
    # FastAPI keeps the original bytes alongside its decoded body. Validate
    # those bytes before the handler can use an already rounded value.
    try:
        loads(await request.body())
    except (UnrepresentableJSONNumber, json.JSONDecodeError, UnicodeError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
