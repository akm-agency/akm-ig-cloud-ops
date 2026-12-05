"""Stateless model conversations, durable Gemini outage clock, fixed provider origins."""
import base64
import json
import os
from io import BytesIO
from pathlib import Path
import time

import requests
from PIL import Image


class Rejected(ValueError):
    """The editorial result did not pass a content-quality requirement."""


class Unavailable(RuntimeError):
    """A remote provider or its credential is unavailable."""


def read(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def api(url, body, headers, timeout=90):
    try:
        response = requests.post(url, json=body, headers=headers, timeout=(8, timeout), allow_redirects=False)
    except requests.RequestException as exc:
        raise Unavailable(type(exc).__name__) from None
    if response.status_code != 200:
        raise Unavailable(f"HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise Unavailable("Invalid HTTP response") from None


def object_from(answer):
    try:
        result = json.loads(answer.strip().removeprefix("```json").removeprefix("```").removesuffix("```"))
    except (ValueError, TypeError, AttributeError):
        raise Rejected("Model returned invalid JSON") from None
    if not isinstance(result, dict):
        raise Rejected("Expected a single JSON object")
    return result


def encoded(images, stage):
    result=[]
    for path in images:
        if stage in ("critic","revision"):
            # Each final JPEG is independently visible at typical Instagram phone display width.
            # Sending full 1080px files can exceed forward proxy request limits.
            with Image.open(path) as original:
                reduced=original.convert("RGB")
                reduced.thumbnail((448,560),Image.Resampling.LANCZOS)
                buf=BytesIO()
                reduced.save(buf,"JPEG",quality=80,optimize=True)
                data=buf.getvalue()
        else:
            data=Path(path).read_bytes()
        result.append(base64.b64encode(data).decode("ascii"))
    return result


def schema(stage, image_count=0):
    string = {"type":"STRING"}
    def obj(**fields):
        return {"type":"OBJECT","properties":fields,"required":list(fields)}
    def array(item, **bounds):
        return {"type":"ARRAY","items":item,**bounds}
    if stage == "claim_audit":
        boolean={"type":"BOOLEAN"}
        claim=obj(claim=string,url=string,quote=string,ok=boolean)
        number=obj(literal=string,claimed_role=string,source_role=string,role_agrees=boolean)
        segment=obj(index={"type":"INTEGER"},ok=boolean,claims=array(claim),numbers=array(number))
        return obj(ok=boolean,segments=array(segment))
    if stage == "research_editor":
        return obj(pitches=array(obj(query=string,image_query=string,tension=string,payoff=string,cover_photo=string),minItems=2,maxItems=2))
    if stage == "photo_search":
        return obj(searches=array(obj(slide={"type":"INTEGER"},query=string),maxItems=3))
    if stage == "writer":
        card = obj(text=string, fact_query=string, image_queries=array(string,minItems=2,maxItems=2))
        return obj(research_id={"type":"INTEGER"},title=string,topic=string,caption=string,
                   editorial_test=obj(reference_id={"type":"INTEGER"},
                                      primary_metric={"type":"STRING","enum":["shares_per_1000","follows_per_1000"]},
                                      recipient=string,payoff=string),
                   cards=array(card,minItems=7,maxItems=7))
    if stage=="revision":
        return obj(cards=array(string,minItems=image_count,maxItems=image_count),caption=string)
    if stage=="copy_editor":
        return obj(cards=array(string,maxItems=9),caption=string)
    if stage == "picture_editor":
        return obj(picks=array({"type":"STRING","nullable":True},minItems=7,maxItems=9))
    if stage == "critic":
        scores = {k:{"type":"NUMBER"} for k in ("stop","spread","follow","fit")}
        checks = {k:{"type":"BOOLEAN"} for k in ("factual","readable","images_match","story","niche_fit","safe")}
        return obj(parts=obj(**scores), checks=obj(**checks), blocking=array(string), best=string, worst=string,
                   proofs=array(obj(slide={"type":"INTEGER"},status=string,evidence_id=string,reason=string)))
    return obj(ok={"type":"BOOLEAN"})


class Models:
    def __init__(self, state_dir):
        self.path = state_dir / "gemini_health.json"
        self.used = []
        self.last_model = None

    def gemini(self, stage, prompt, images):
        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise Unavailable("GEMINI_API_KEY missing")
        # First the production batch's models, then two additional multimodal models
        # verified using the same Google project. Keep a successful model for this one post.
        names = ("gemini-3.6-flash","gemini-3.5-flash","gemini-3.5-flash-lite",
                 "gemini-3-flash-preview","gemini-3.1-flash-lite")
        if self.last_model:
            names = (self.last_model,) + tuple(m for m in names if m != self.last_model)
        parts = [{"text":prompt}] + [{"inlineData":{"mimeType":"image/jpeg","data":b}} for b in images]
        body = {"contents":[{"role":"user","parts":parts}],
                "generationConfig":{"temperature":0.45 if stage == "writer" else 0.12,
                                    "responseMimeType":"application/json", "responseSchema":schema(stage,len(images)),
                                    "maxOutputTokens":9000}}
        errors = []
        incomplete = None
        for model in names:
            try:
                data = api(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                           body, {"x-goog-api-key":key}, timeout=75 if stage=="critic" else 55)
            except Unavailable as err:
                errors.append(f"{model} {err}")
                continue
            candidates = data.get("candidates") or []
            reason = candidates[0].get("finishReason") if candidates else (data.get("promptFeedback") or {}).get("blockReason")
            if reason in ("MAX_TOKENS","OTHER"):
                incomplete = f"{model} returned {reason}"
                continue
            if reason != "STOP":
                raise Rejected(f"Gemini did not finish the editorial response ({str(reason)[:55]})")
            answer = "".join(p.get("text", "") for p in candidates[0].get("content",{}).get("parts",[]) if not p.get("thought"))
            self.last_model = model
            return model, answer
        if incomplete:
            raise Rejected(incomplete)
        raise Unavailable(", ".join(errors))

    def fallback(self, stage, prompt, images):
        if os.environ.get("ROUTERAI_API_KEY"):
            name, url, key = "routerai", "https://routerai.ru/api/v1/chat/completions", os.environ["ROUTERAI_API_KEY"]
        elif os.environ.get("OPENROUTER_API_KEY"):
            name, url, key = "openrouter", "https://openrouter.ai/api/v1/chat/completions", os.environ["OPENROUTER_API_KEY"]
        else:
            raise Unavailable("No configured reserve provider")
        model = "z-ai/glm-5.3" if stage in ("writer","copy_editor","research_editor","photo_search") else "anthropic/claude-haiku-5.5"
        parts = [{"type":"text","text":prompt}]
        parts.extend({"type":"image_url","image_url":{"url":"data:image/jpeg;base64,"+img}} for img in images)
        body = {"model":model, "messages":[{"role":"user","content":parts}], "max_tokens":6500, "temperature":0.2}
        reply = api(url, body, {"Authorization":f"Bearer {key}"})
        choices = reply.get("choices") or []
        if not choices or choices[0].get("finish_reason") != "stop":
            raise Rejected("Reserve provider returned no completed editorial response")
        return name+"/"+model, choices[0].get("message",{}).get("content")

    def ask(self, stage, prompt, images=()):
        payload = encoded(images,stage)
        health = read(self.path, {})
        try:
            model, answer = self.gemini(stage, prompt, payload)
        except Rejected:
            if health.get("unavailable_since"):
                save(self.path, {"recovered_at":time.time()})
            raise
        except Unavailable as err:
            now = time.time()
            since = health.get("unavailable_since") or now
            save(self.path, {"unavailable_since":since, "last_probe":now, "reason":str(err)})
            if now - since < 1800:
                raise Unavailable("Gemini unavailable, reserve gate closed: "+str(err)) from None
            model, answer = self.fallback(stage, prompt, payload)
        else:
            if health.get("unavailable_since"):
                save(self.path, {"recovered_at":time.time()})
        self.used.append({"stage":stage, "model":model})
        return object_from(answer)
