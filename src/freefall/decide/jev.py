"""Opt-in TypeSafe System One adapter. No network access until decide().

Talks to TypeSafe directly (`jev[:<model>]`, POST /systemone) or to the same
model through OpenRouter's Decisions API (`jev:openrouter:typesafe/jev-1.14`,
POST /decisions), so one OpenRouter key covers planner and decider.
"""

import asyncio
import base64
import json
import math
import os
from time import monotonic, perf_counter
from uuid import uuid4

import httpx

from ..commands import GRID
from .structured import answers, levels, validate


def systemone_questions(questions):
    items = {}
    for q in questions:
        item = {"instructions": q.instructions, "type": q.kind}
        if q.kind == "predicate":
            item["type"] = "noul"
        elif q.kind == "choice":
            item["criteria"] = {option: option for option in q.options}
        else:
            item["criteria"] = levels(q)
        items[q.name] = item
    return items


def systemone_answers(questions, reply, backend, start):
    """Answers from a System One reply; ValueError when it is malformed."""
    table = reply.get("answers") if isinstance(reply, dict) else None
    if not isinstance(table, dict):
        raise ValueError("System One reply has no answers object")
    rows = []
    for name, row in table.items():
        if not isinstance(row, dict):
            raise ValueError("Invalid decision answer")
        if row.get("type") == "noul":
            if "noul" not in row:
                raise ValueError("Missing noul in decision answer")
            row = {"type": "predicate", "probability": row["noul"]}
        rows.append(dict(row, name=name))
    return answers(questions, rows, backend, start)


class JevDecider:
    def __init__(self, model="jev-latest", *, api_key=None, base_url="https://api.typesafe.ai/v1", openrouter=False):
        self.model = model
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        # OpenRouter serves Jev as "typesafe/jev-x.y" on POST /decisions.
        self.openrouter = openrouter
        self.name = f"openrouter:{model}" if openrouter else f"typesafe:{model}"
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    def _borrow_client(self, *, timeout: float, follow_redirects: bool | None = None) -> tuple[httpx.AsyncClient, bool]:
        kwargs: dict = {"timeout": timeout}
        if follow_redirects is not None:
            kwargs["follow_redirects"] = follow_redirects
        # Tests patch httpx.AsyncClient with a MockTransport factory per context.
        if type(httpx.AsyncClient) is not type:
            return httpx.AsyncClient(**kwargs), True
        loop = asyncio.get_running_loop()
        if self._client is None or self._client.is_closed or self._client_loop is not loop:
            self._client = httpx.AsyncClient(**kwargs)
            self._client_loop = loop
        return self._client, False

    async def aclose(self) -> None:
        client, self._client, self._client_loop = self._client, None, None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def decide(self, questions, *, text="", images=(), state=None):
        if not questions:
            return []
        validate(questions)
        start = perf_counter()
        evidence = {"text": text, "context": state or {}}
        reply = await self._request(systemone_questions(questions), evidence, images)
        return systemone_answers(questions, reply, self.name, start)

    async def locate(self, target, frame, *, hint: tuple[int, int] | None = None):
        """Jev boxes refer to the original shared JPEG."""
        if self.openrouter:
            raise ValueError("box requires the direct System One endpoint")
        query = {"target": {"type": "box", "instructions": target}}
        reply = await self._request(query, {}, [frame])
        answer = reply["answers"]["target"]
        if answer.get("type") != "box" or not answer.get("box"):
            return None
        box = answer["box"]
        values = [box[k] for k in ("left", "top", "right", "bottom")] + [answer.get("confidence")]
        if not all(type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 1 for v in values):
            return None
        left, top, right, bottom, confidence = values
        if confidence < 0.8 or left >= right or top >= bottom:
            return None
        if hint is not None:
            # Allow half a grid step for the model's rounding plus half a
            # source pixel for the conversion to a pixel center.
            for pixel, size, low, high in (
                (hint[0], frame.width, left, right),
                (hint[1], frame.height, top, bottom),
            ):
                margin = 0.5 / GRID + 0.5 / size
                if not low - margin <= (pixel + 0.5) / size <= high + margin:
                    return None
        return int((left + right) * frame.width / 2), int((top + bottom) * frame.height / 2)

    async def _request(self, questions, evidence, images):
        body = {"model": self.model, "state": evidence, "questions": questions}
        path = "systemone"
        if self.openrouter:
            # OpenRouter takes inline image parts in a `state` array.
            path = "decisions"
            body["state"] = [json.dumps(evidence)] + [
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(f.jpeg).decode("ascii")},
                }
                for f in images
            ]
        elif images:
            assets = {
                str(uuid4()): {
                    "type": "image",
                    "format": "jpg",
                    "data_base64": base64.b64encode(f.jpeg).decode("ascii"),
                }
                for f in images
            }
            evidence["frames"] = list(assets)
            body["assets"] = assets
        return await self._send(path, body, bool(images))

    async def _send(self, path, body, images):
        key = self.api_key or os.environ["OPENROUTER_API_KEY" if self.openrouter else "TYPESAFE_API_KEY"]
        headers = {"Authorization": f"Bearer {key}"}
        if images and not self.openrouter:
            headers["TypeSafe-Danger-Zone-Images"] = "true"
        client, ephemeral = self._borrow_client(timeout=30)
        if ephemeral:
            async with client:
                response = await client.post(f"{self.base_url}/{path}", json=body, headers=headers)
        else:
            response = await client.post(f"{self.base_url}/{path}", json=body, headers=headers)
        response.raise_for_status()
        return response.json()


class RaixisJevDecider(JevDecider):
    """Use the same desktop OAuth session as Raixis planning, never a vendor key."""

    _TOKEN_CACHE_S = 15.0

    def __init__(self):
        from .. import raixis_auth

        super().__init__(base_url=raixis_auth.api_base() + "/api/seeddive/v1")
        self.name = "raixis:jev-latest"
        self._cached_token: tuple[str, float] | None = None

    async def _access_token(self, *, force_refresh: bool = False) -> tuple[str, bool]:
        from .. import raixis_auth

        now = monotonic()
        if not force_refresh and self._cached_token is not None and now < self._cached_token[1]:
            return self._cached_token[0], True
        token = await asyncio.to_thread(raixis_auth.get_access_token, use_env_token=False)
        if not token:
            self._cached_token = None
            raise ValueError("Raixis login required for Jev")
        self._cached_token = (token, monotonic() + self._TOKEN_CACHE_S)
        return token, False

    async def aclose(self) -> None:
        self._cached_token = None
        await super().aclose()

    async def _send(self, path, body, images):
        from .. import raixis_auth

        token, from_cache = await self._access_token()
        url = f"{self.base_url}/{path}"
        base_headers = raixis_auth.client_headers()
        client, ephemeral = self._borrow_client(timeout=6, follow_redirects=False)
        if ephemeral:
            async with client:
                response = await client.post(
                    url, json=body, headers={**base_headers, "Authorization": f"Bearer {token}"}
                )
                if response.status_code == 401 and from_cache:
                    token, _ = await self._access_token(force_refresh=True)
                    response = await client.post(
                        url, json=body, headers={**base_headers, "Authorization": f"Bearer {token}"}
                    )
        else:
            response = await client.post(url, json=body, headers={**base_headers, "Authorization": f"Bearer {token}"})
            if response.status_code == 401 and from_cache:
                token, _ = await self._access_token(force_refresh=True)
                response = await client.post(
                    url, json=body, headers={**base_headers, "Authorization": f"Bearer {token}"}
                )
        response.raise_for_status()
        return response.json()


def create(model, config):
    if model and model.startswith("openrouter:"):
        # jev:openrouter:typesafe/jev-1.14 -> OpenRouter Decisions API
        return JevDecider(
            model.split(":", 1)[1],
            api_key=config.api_key("openrouter"),
            base_url=config.base_url("openrouter") or "https://openrouter.ai/api/v1",
            openrouter=True,
        )
    return JevDecider(
        model or "jev-latest",
        api_key=config.api_key("typesafe"),
        base_url=config.base_url("typesafe") or "https://api.typesafe.ai/v1",
    )
