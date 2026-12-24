"""Send one explicitly routed authoring request to a configured model endpoint."""

import json
import os
import ssl
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        return None


def complete(payload):
    base_url = os.environ.get("AUTHOR_BASE_URL", "").rstrip("/")
    endpoint = urlsplit(base_url)
    if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.query or endpoint.fragment:
        raise ValueError("AUTHOR_BASE_URL must be an HTTPS URL without credentials or query parameters.")
    if not payload.get("model") or not payload.get("messages"):
        raise ValueError("An authoring request must name a model and supply its messages.")
    headers = {"Content-Type": "application/json"}
    if token := os.environ.get("AUTHOR_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    context = ssl.create_default_context(cafile=os.environ.get("AUTHOR_CA"))
    opener = build_opener(HTTPSHandler(context=context), NoRedirect())
    request = Request(base_url + "/chat/completions", data=json.dumps(payload).encode(), headers=headers)
    with opener.open(request, timeout=240) as response:
        result = json.load(response)
    choice = result["choices"][0]
    content = choice["message"]["content"]
    finish = choice.get("finish_reason")
    if finish != "stop":
        raise ValueError(f"The model did not finish the authoring response (finish reason: {finish}).")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("The model returned no authoring content.")
    return {"model": result["model"], "content": content, "usage": result.get("usage")}


def main():
    try:
        print(json.dumps(complete(json.load(sys.stdin)), ensure_ascii=False))
    except HTTPError as error:
        raise SystemExit(f"Authoring endpoint returned HTTP {error.code}.") from None
    except (URLError, TimeoutError):
        raise SystemExit("The authoring endpoint could not complete the request.") from None
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
