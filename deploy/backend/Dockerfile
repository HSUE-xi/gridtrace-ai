# 從專案根目錄建置，程式檔清單與 lab/Dockerfile 相同。
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --disable-pip-version-check --only-binary=:all: --no-cache-dir -r requirements.txt
COPY main.py models.py receiver.py state.py storage.py phase3.py auth.py phase4.py ./
COPY deploy/backend/start.py ./
USER 10001
CMD ["python", "start.py"]
