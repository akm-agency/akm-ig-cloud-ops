"""Stateless model conversations, durable Gemini outage clock, fixed provider origins."""
import base64
import json
import os
from pathlib import Path
import time

import requests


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


def encoded(images):
    return [base64.b64encode(Path(path).read_bytes()).decode("ascii") for path in images]


def schema(stage):
    string = {"type":"STRING"}
    def obj(**fields):
        return {"type":"OBJECT","properties":fields,"required":list(fields)}
    def array(item, **bounds):
        return {"type":"ARRAY","items":item,**bounds}
    if stage == "writer":
        card = obj(text=string, fact_query=string, image_queries=array(string,minItems=2,maxItems=2))
        return obj(title=string,topic=string,caption=string,
                   editorial_test=obj(reference_url=string,primary_metric=string,recipient=string,payoff=string),
                   cards=array(card,minItems=7,maxItems=7))
    if stage == "copy_editor":
        return obj(cards=array(string,minItems=7,maxItems=9),caption=string)
    if stage == "picture_editor":
        return obj(picks=array({"type":"STRING","nullable":True},minItems=7,maxItems=9))
    if stage == "critic":
        scores = {k:{"type":"NUMBER"} for k in ("stop","spread","follow","fit")}
        checks = {k:{"type":"BOOLEAN"} for k in ("factual","readable","images_match","story","niche_fit","safe")}
        return obj(parts=obj(**scores), checks=obj(**checks), blocking=array(string), best=string, worst=string,
                   proofs=array(obj(slide={"type":"INTEGER"},status=string,url=string,quote=string,reason=string)))
    return obj(ok={"type":"BOOLEAN"})


class Models:
    def __init__(self, state_dir):
        self.path = state_dir / "gemini_health.json"
        self.used = []

    def gemini(self, stage, prompt, images):
        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise Unavailable("GEMINI_API_KEY missing")
        # The same Flash families used by work/ig_1202_batch/gemini_api.py.
        names = ("gemini-3.6-flash","gemini-3.5-flash","gemini-3.5-flash-lite")
        parts = [{"text":prompt}] + [{"inlineData":{"mimeType":"image/jpeg","data":b}} for b in images]
        body = {"contents":[{"role":"user","parts":parts}],
                "generationConfig":{"temperature":0.45 if stage == "writer" else 0.12,
                                    "responseMimeType":"application/json", "responseSchema":schema(stage),
                                    "maxOutputTokens":9000}}
        errors = []
        for model in names:
            try:
                data = api(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                           body, {"x-goog-api-key":key})
            except Unavailable as err:
                errors.append(f"{model} {err}")
                continue
            candidates = data.get("candidates") or []
            if not candidates or candidates[0].get("finishReason") != "STOP":
                raise Rejected("Gemini returned no completed editorial response")
            answer = "".join(p.get("text", "") for p in candidates[0].get("content",{}).get("parts",[]) if not p.get("thought"))
            return model, answer
        raise Unavailable(", ".join(errors))

    def fallback(self, stage, prompt, images):
        if os.environ.get("ROUTERAI_API_KEY"):
            name, url, key = "routerai", "https://routerai.ru/api/v1/chat/completions", os.environ["ROUTERAI_API_KEY"]
        elif os.environ.get("OPENROUTER_API_KEY"):
            name, url, key = "openrouter", "https://openrouter.ai/api/v1/chat/completions", os.environ["OPENROUTER_API_KEY"]
        else:
            raise Unavailable("No configured reserve provider")
        model = "z-ai/glm-5.3" if stage in ("writer","copy_editor") else "anthropic/claude-haiku-5.5"
        parts = [{"type":"text","text":prompt}]
        parts.extend({"type":"image_url","image_url":{"url":"data:image/jpeg;base64,"+img}} for img in images)
        body = {"model":model, "messages":[{"role":"user","content":parts}], "max_tokens":6500, "temperature":0.2}
        reply = api(url, body, {"Authorization":f"Bearer {key}"})
        choices = reply.get("choices") or []
        if not choices or choices[0].get("finish_reason") != "stop":
            raise Rejected("Reserve provider returned no completed editorial response")
        return name+"/"+model, choices[0].get("message",{}).get("content")

    def ask(self, stage, prompt, images=()):
        payload = encoded(images)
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
