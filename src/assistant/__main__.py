"""`python -m assistant`: the same as the `assistant` command (the service runs it this way)."""

from assistant.cli import app

if __name__ == "__main__":
    app(prog_name="assistant")
