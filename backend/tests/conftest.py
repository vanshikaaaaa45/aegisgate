"""Keep the unit tests hermetic: never pick up real provider keys from the shell or .env."""

import os

os.environ["GROQ_API_KEY"] = ""
os.environ["OPENAI_API_KEY"] = ""
os.environ["APP_ENV"] = "development"
