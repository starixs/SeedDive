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
from time import perf_counter
from uuid import uuid4

import httpx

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

    async def decide(self, questions, *, text="", images=(), state=None):
        if not questions:
            return []
        validate(questions)
        start = perf_counter()
        evidence = {"text": text, "context": state or {}}
        reply = await self._request(systemone_questions(questions), evidence, images)
        return systemone_answers(questions, reply, self.name, start)

    async def locate(self, target, frame):
        """Jev boxes refer to the source JPEG, without the realtime VIEW footer."""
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
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"{self.base_url}/{path}",
                json=body,
                headers=headers,
            )
            response.raise_for_status()
            return response.json()


class RaixisJevDecider(JevDecider):
    """Use the same desktop OAuth session as Raixis planning, never a vendor key."""

    def __init__(self):
        from .. import raixis_auth

        super().__init__(base_url=raixis_auth.api_base() + "/api/seeddive/v1")
        self.name = "raixis:jev-latest"

    async def _send(self, path, body, images):
        from .. import raixis_auth

        token = await asyncio.to_thread(raixis_auth.get_access_token, use_env_token=False)
        if not token:
            raise ValueError("Raixis login required for Jev")
        async with httpx.AsyncClient(timeout=6, follow_redirects=False) as client:
            response = await client.post(
                f"{self.base_url}/{path}", json=body, headers={"Authorization": f"Bearer {token}"}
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
