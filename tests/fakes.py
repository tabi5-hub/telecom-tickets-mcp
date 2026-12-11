"""Fake models for offline tests: no network, no API key."""

import json
import re

from google.genai import errors


def api_error(code, status="UNAVAILABLE"):
    cls = errors.ServerError if code >= 500 else errors.ClientError
    return cls(code, {"error": {"code": code, "message": "This model is currently experiencing high demand.",
                                "status": status}})


def sql_reply(sql):
    return json.dumps({"sql": sql})


def refuse_reply(reason="Not available in these tables."):
    return json.dumps({"refuse": reason})


def question_of(prompt):
    return re.search(r"<question>\n(.*)\n</question>", prompt, re.S).group(1)


class FakeModel:
    """Answers from `replies`, a dict {model name: reply text or exception} or a callable
    (prompt, model) -> reply. Records every call."""

    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def generate(self, prompt, model):
        self.calls.append((model, prompt))
        reply = self.replies(prompt, model) if callable(self.replies) else self.replies[model]
        if isinstance(reply, BaseException):
            raise reply
        return reply
