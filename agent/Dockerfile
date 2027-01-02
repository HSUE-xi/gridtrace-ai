# Build from repo root with build context agent/:
#   docker build -t gridtrace-agent:local -f agent/Dockerfile agent/
FROM python:3.12-slim-bookworm
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GRIDTRACE_NETWORK_MODE=compose
COPY requirements.txt ./
RUN pip install --disable-pip-version-check --only-binary=:all: --no-cache-dir --retries 2 --timeout 25 -r requirements.txt
COPY __init__.py app.py backend.py environment.py explain.py main.py model.py network.py probe.py query.py recalc.py simulator.py submission.py ./agent/
USER 10001
EXPOSE 8001
CMD ["python", "-B", "-m", "uvicorn", "agent.app:app", "--host", "0.0.0.0", "--port", "8001"]
