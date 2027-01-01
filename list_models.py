import os
import sys

from dotenv import load_dotenv
from google import genai
from google.genai import types


def main() -> None:
    load_dotenv()
    try:
        with genai.Client(
            api_key=os.environ["GEMINI_API_KEY"],
            http_options=types.HttpOptions(
                timeout=30000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        ) as client:
            for model in client.models.list():
                if "generateContent" in (model.supported_actions or []):
                    print(model.name)
    except Exception as exc:  # pylint: disable=broad-exception-caught  # Preserve safe failure reporting.
        # API errors can contain URLs or credentials. Report only safe fields.
        print(f"Model listing failed ({type(exc).__name__}, code {getattr(exc, 'code', None)}).")
        sys.exit(1)


if __name__ == "__main__":
    main()
