# 從專案根目錄建置。
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app/simulator
COPY simulator/requirements.txt simulator/requirements-lock.txt ./
# 鎖定檔只用來限制間接套件的版本。
RUN pip install --disable-pip-version-check --only-binary=:all: --no-cache-dir -r requirements.txt -c requirements-lock.txt
COPY simulator/configs ./configs
COPY simulator/data ./data
COPY simulator/scripts ./scripts
COPY simulator/src ./src
USER 10001
CMD ["uvicorn", "src.api:app", "--host", "0.0.0.0", "--port", "8003", "--workers", "1"]
