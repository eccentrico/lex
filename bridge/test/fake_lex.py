"""Stand-in for `python -m lex.imessage`, used by src/lex.test.ts."""
import json
import sys
import time

for raw in sys.stdin:
    msg = json.loads(raw)
    text = msg["text"]
    print("not protocol, must be ignored", flush=True)
    if text == "crash":
        sys.exit(3)
    if text == "hang":
        time.sleep(60)
    reply = {"id": msg["id"], "text": f"re: {text}"}
    if text.startswith("react:"):
        reply["react"] = text.split(":", 1)[1]
    if text.startswith("images:"):
        reply["images"] = text.split(":", 1)[1].split(",")
    if text == "images-junk":
        reply["images"] = "ITC-0123456789.png"
    print(json.dumps(reply), flush=True)
