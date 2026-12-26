FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pyproject.toml ./
COPY src/ ./src/
RUN python -m pip install --no-cache-dir '.[online]' \
    && useradd --uid 10001 --create-home rasp
USER rasp
CMD ["uvicorn", "rasp.web.online:create_online_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
