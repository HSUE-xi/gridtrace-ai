FROM python:3.12-bookworm
WORKDIR /app
COPY requirements.txt .
RUN pip install --disable-pip-version-check --only-binary=:all: --no-cache-dir --retries 2 --timeout 25 -r requirements.txt
COPY main.py models.py receiver.py state.py storage.py phase3.py auth.py phase4.py ./
COPY examples/v0.2/ ./samples/
COPY lab/*.py ./
USER 10001
CMD ["python","-B","start.py"]
