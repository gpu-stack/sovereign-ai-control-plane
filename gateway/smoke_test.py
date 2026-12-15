import os
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

client = OpenAI(
    base_url="http://localhost:4000/v1",
    api_key=os.environ["LITELLM_MASTER_KEY"],
)

for alias in ["triage-small", "worker-large"]:
    resp = client.chat.completions.create(
        model=alias,
        messages=[{"role": "user", "content": "Reply with one word: READY"}],
        max_tokens=64,
    )
    msg = resp.choices[0].message
    text = (msg.content or getattr(msg, "reasoning_content", "") or "").strip()
    print(f"[{alias}] -> {text} (finish_reason={resp.choices[0].finish_reason})")
