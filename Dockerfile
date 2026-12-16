FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt pyproject.toml README.md ./
RUN pip install --no-cache-dir -r requirements.txt
COPY src ./src
RUN pip install --no-cache-dir --no-deps .
RUN useradd --system --no-create-home shim
USER shim
EXPOSE 8000
# Configuration: mount config.toml at /app/config.toml and pass secrets as environment variables.
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"
CMD ["uvicorn", "gitea_jira_dvcs.app:app", "--host", "0.0.0.0", "--port", "8000"]
