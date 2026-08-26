"""OpenAI-compatible client. DeepSeek today; any base_url tomorrow."""
import os

from openai import OpenAI


def make_client() -> OpenAI:
    return OpenAI(api_key=os.environ["OPENAI_API_KEY"],
                  base_url=os.environ.get("OPENAI_BASE_URL",
                                          "https://api.deepseek.com"))


def default_model() -> str:
    return os.environ.get("LEX_MODEL", "deepseek-v4-flash")


def reasoning_effort() -> str:
    """How much chain-of-thought to ask for. Default off, and measured.

    deepseek-v4-flash reasons BEFORE it answers, out of the same max_tokens
    budget. On a real TCS synthesis: reasoning on took 136.9s, spent all 16000
    tokens on 56k chars of reasoning, emitted 911 chars of answer and parsed to
    nothing. Reasoning off took 17.9s, 2119 tokens, and produced the complete
    report. Not a speed-for-quality trade — it was worse both ways, because
    reasoning length is unbounded and crowds the answer out of the budget.

    Set LEX_REASONING_EFFORT to "" on an endpoint that rejects the parameter
    (plain OpenAI chat models 400 on it), or to low/medium/high to turn it on.
    """
    return os.environ.get("LEX_REASONING_EFFORT", "none")
