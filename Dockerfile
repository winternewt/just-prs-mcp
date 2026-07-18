# Minimal uv-based image for self-hosting (streamable HTTP).
# Smithery GitHub-connect uses runtime: python + [tool.smithery] instead of this file.
FROM python:3.13-slim

# uv (and uvx) from the official distroless image.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app
COPY . .

# Install only runtime deps into a project venv.
RUN uv sync --no-dev --frozen

ENV PRS_MCP_TRANSPORT=http \
    PRS_MCP_HOST=0.0.0.0 \
    PRS_MCP_PORT=3011
EXPOSE 3011

CMD ["uv", "run", "just-prs-mcp", "http", "--host", "0.0.0.0", "--port", "3011"]
