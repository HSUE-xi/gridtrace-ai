# 假服務，從專案根目錄建置。只用 Python 內建功能，不安裝套件。
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY deploy/mocks/mock.py examples/v0.2/model-result.json ./
USER 10001
ENTRYPOINT ["python", "mock.py"]
