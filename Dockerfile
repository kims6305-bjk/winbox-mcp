# Glama introspection image. winbox.py is a stdio MCP server (stdlib only).
# Real use needs a Windows host with Windows Sandbox; tools/list works anywhere.
FROM python:3.12-slim
WORKDIR /app
COPY winbox.py ./
COPY guest ./guest
ENTRYPOINT ["python", "winbox.py"]
