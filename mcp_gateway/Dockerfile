FROM python:3.12.14-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONPATH=/app/src:/app
WORKDIR /app
COPY mcp_gateway/requirements.lock /tmp/requirements.lock
RUN python -m pip install --no-cache-dir -r /tmp/requirements.lock && python -m pip check
COPY src/controlplane/__init__.py src/controlplane/mcp_contracts.py src/controlplane/policy.py /app/src/controlplane/
COPY mcp_gateway/ /app/mcp_gateway/
RUN useradd --create-home --uid 10001 mcpuser && mkdir -p /config /control-config /evidence-config /api-config /remote-config /host-config && chown -R mcpuser:mcpuser /config /control-config /evidence-config /api-config /remote-config /host-config
USER mcpuser
CMD ["python", "-m", "uvicorn", "mcp_gateway.server:build_app", "--factory", "--host", "0.0.0.0", "--port", "8002", "--no-access-log"]
